#!/usr/bin/env python3
"""
HK TV INDEX - Weekly Automated Public Data Collector (GitHub Actions Ready)
Zero third-party Python dependencies (pure Python 3 standard library).

Collects 4 automated public pillars across TVB, ViuTV, and HOY TV:
  1. Wikimedia Pageviews API (zh.wikipedia + zh-yue.wikipedia) for current & previous 7 days
  2. Google News HK RSS (zh-HK) for 7-day article count, unique HK outlets, & top headlines
  3. YouTube 7-Day Public Search (alias-matched video count, top-10 views, & top video)
  4. LIHKG Public Search API (polite 18-second interval + 429 retry for 7-day threads, replies, & 1001 burst count)

Automatically compares with previous data/latest.json to compute prev_rank (▲/▼/NEW/—),
archives each week to data/history/YYYY-WXX.json, and writes data/latest.json.
"""

import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

HKT = timezone(timedelta(hours=8))
REPO_ROOT = Path(__file__).resolve().parent.parent
SHOWS_FILE = REPO_ROOT / "shows.json"
DATA_DIR = REPO_ROOT / "data"
HISTORY_DIR = DATA_DIR / "history"
LATEST_FILE = DATA_DIR / "latest.json"

WIKI_HEADERS = {"User-Agent": "HKTVIndexBot/2.0 (https://hktvindex.github.io/hktvindex/)"}
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
    "Accept-Language": "zh-HK,zh-TW;q=0.9,zh;q=0.8",
}

LIHKG_DELAY_SEC = float(os.environ.get("LIHKG_DELAY_SEC", "18"))


def get_week_window(now_hkt: datetime) -> dict:
    """Calculate the most recent completed Mon-Sun week window (in HKT)."""
    # Find most recent Sunday <= today
    days_since_sun = (now_hkt.weekday() + 1) % 7
    if days_since_sun == 0:
        # Running on Sunday -> use previous Mon-Sun unless evening
        end_dt = now_hkt if now_hkt.hour >= 22 else now_hkt - timedelta(days=7)
    else:
        end_dt = now_hkt - timedelta(days=days_since_sun)
    end_dt = end_dt.replace(hour=23, minute=59, second=59, microsecond=0)
    start_dt = (end_dt - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
    prev_end_dt = start_dt - timedelta(seconds=1)
    prev_start_dt = (prev_end_dt - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)

    iso_year, iso_week, _ = start_dt.isocalendar()
    return {
        "iso_key": f"{iso_year}-W{iso_week:02d}",
        "week_label": f"{iso_year}年第{iso_week}週",
        "date_range": f"{start_dt.strftime('%Y.%m.%d')} – {end_dt.strftime('%m.%d')}",
        "curr_start_str": start_dt.strftime("%Y%m%d"),
        "curr_end_str": end_dt.strftime("%Y%m%d"),
        "prev_start_str": prev_start_dt.strftime("%Y%m%d"),
        "prev_end_str": prev_end_dt.strftime("%Y%m%d"),
        "start_ts": int(start_dt.timestamp()),
        "end_ts": int((end_dt + timedelta(hours=12)).timestamp()),  # small buffer for late Sunday night live threads
    }


def fetch_wiki_views(project: str, titles: list[str], start_str: str, end_str: str) -> tuple[int, str | None]:
    for title in titles:
        encoded = urllib.parse.quote(title.replace(" ", "_"), safe="")
        url = (
            f"https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/"
            f"{project}/all-access/user/{encoded}/daily/{start_str}/{end_str}"
        )
        for attempt in range(2):
            try:
                req = urllib.request.Request(url, headers=WIKI_HEADERS)
                with urllib.request.urlopen(req, timeout=12) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    total = sum(item.get("views", 0) for item in data.get("items", []))
                    if total > 0:
                        return total, title
                    break
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    break
                time.sleep(1.5)
            except Exception:
                time.sleep(1.5)
    return 0, None


def fetch_gnews_hk(query: str) -> dict:
    q = urllib.parse.quote(f"{query} when:7d")
    url = f"https://news.google.com/rss/search?q={q}&hl=zh-HK&gl=HK&ceid=HK:zh-Hant"
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=BROWSER_HEADERS)
            with urllib.request.urlopen(req, timeout=14) as resp:
                xml_bytes = resp.read()
            root = ET.fromstring(xml_bytes)
            items = root.findall(".//item")
            sources = set()
            headlines = []
            for item in items:
                src = item.find("source")
                if src is not None and src.text:
                    sources.add(src.text.strip())
                title_el = item.find("title")
                if title_el is not None and title_el.text and len(headlines) < 3:
                    headlines.append(title_el.text.strip())
            return {
                "news_articles_7d": len(items),
                "news_sources_7d": len(sources),
                "top_headlines": headlines,
            }
        except Exception:
            time.sleep(2.0 * (attempt + 1))
    return {"news_articles_7d": 0, "news_sources_7d": 0, "top_headlines": []}


def fetch_yt_week_stats(query: str, aliases: list[str]) -> dict:
    url = (
        "https://www.youtube.com/results?search_query="
        + urllib.parse.quote(query)
        + "&sp=EgIIAw%253D%253D"
    )
    aliases_lower = [a.lower() for a in aliases]
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=BROWSER_HEADERS)
            html = urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "ignore")
            m = re.search(r"var ytInitialData = (\{.*?\});</script>", html)
            if not m:
                time.sleep(2.0)
                continue
            data = json.loads(m.group(1))
            matched = []
            seen_ids = set()

            def walk(obj):
                if isinstance(obj, dict):
                    if "videoRenderer" in obj:
                        v = obj["videoRenderer"]
                        vid = v.get("videoId")
                        if vid and vid not in seen_ids:
                            title = "".join(r.get("text", "") for r in v.get("title", {}).get("runs", []))
                            if any(a in title.lower() for a in aliases_lower):
                                seen_ids.add(vid)
                                vt = v.get("viewCountText", {}).get("simpleText", "")
                                nums = re.sub(r"[^\d]", "", vt)
                                views = int(nums) if nums else 0
                                channel = "".join(r.get("text", "") for r in v.get("ownerText", {}).get("runs", []))
                                matched.append({
                                    "title": title,
                                    "views": views,
                                    "channel": channel,
                                    "url": f"https://www.youtube.com/watch?v={vid}",
                                })
                    for val in obj.values():
                        walk(val)
                elif isinstance(obj, list):
                    for val in obj:
                        walk(val)

            walk(data)
            matched.sort(key=lambda x: x["views"], reverse=True)
            return {
                "yt_videos_7d": len(matched),
                "yt_views_7d": sum(x["views"] for x in matched[:10]),
                "yt_top_video": matched[0] if matched else None,
            }
        except Exception:
            time.sleep(2.5 * (attempt + 1))
    return {"yt_videos_7d": 0, "yt_views_7d": 0, "yt_top_video": None}


def fetch_lihkg_7d(query: str, aliases: list[str], start_ts: int, end_ts: int) -> dict:
    """Polite LIHKG search with exponential backoff on HTTP 429."""
    aliases_lower = [a.lower() for a in aliases]
    url = (
        "https://lihkg.com/api_v2/thread/search?q="
        + urllib.parse.quote(query)
        + "&page=1&count=30&sort=desc_create_time&type=thread"
    )
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": BROWSER_HEADERS["User-Agent"], "Referer": "https://lihkg.com/search"},
            )
            with urllib.request.urlopen(req, timeout=14) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            items = data.get("response", {}).get("items", [])
            posts_7d = 0
            replies_7d = 0
            votes_7d = 0
            burst_1001 = 0
            top_threads = []
            seen = set()

            for it in items:
                tid = it.get("thread_id")
                ct = int(it.get("create_time", 0))
                if not tid or tid in seen:
                    continue
                title = it.get("title", "")
                if not any(a in title.lower() for a in aliases_lower):
                    continue
                if start_ts <= ct <= end_ts:
                    seen.add(tid)
                    rep = int(it.get("no_of_reply", 0))
                    like = int(it.get("like_count", 0))
                    dislike = int(it.get("dislike_count", 0))
                    posts_7d += 1
                    replies_7d += rep
                    votes_7d += like + dislike
                    if rep >= 1000:
                        burst_1001 += 1
                    top_threads.append({
                        "title": title,
                        "replies": rep,
                        "likes": like,
                    })

            top_threads.sort(key=lambda x: (x["replies"], x["likes"]), reverse=True)
            top_desc = (
                f"{top_threads[0]['title']}（{top_threads[0]['replies']}回覆）"
                if top_threads
                else "近 7 日暫無新開討論帖"
            )
            return {
                "lihkg_posts_7d": posts_7d,
                "lihkg_replies_7d": replies_7d,
                "lihkg_votes_7d": votes_7d,
                "lihkg_1001": burst_1001,
                "lihkg_live": True,
                "lihkg_top_thread": top_desc,
            }
        except urllib.error.HTTPError as e:
            if e.code == 429:
                wait_s = 35 * (attempt + 1)
                print(f"  [LIHKG 429] Rate limited on '{query}', waiting {wait_s}s...")
                time.sleep(wait_s)
            else:
                break
        except Exception:
            time.sleep(5)

    return {
        "lihkg_posts_7d": 0,
        "lihkg_replies_7d": 0,
        "lihkg_votes_7d": 0,
        "lihkg_1001": 0,
        "lihkg_live": False,
        "lihkg_top_thread": "本輪連登查詢受限，可於工作室微調",
    }


def log_minmax_normalize(values: list[float]) -> list[float]:
    logs = [math.log1p(max(0.0, v)) for v in values]
    lo, hi = min(logs), max(logs)
    if hi - lo < 1e-9:
        return [50.0 if v > 0 else 0.0 for v in values]
    return [round(((x - lo) / (hi - lo)) * 100.0, 1) for x in logs]


def load_previous_ranks() -> dict[str, int]:
    """Read previous week's rankings from data/latest.json to compute ▲/▼/NEW."""
    if not LATEST_FILE.exists():
        return {}
    try:
        prev = json.loads(LATEST_FILE.read_text(encoding="utf-8"))
        return {s["id"]: idx + 1 for idx, s in enumerate(prev.get("shows", []))}
    except Exception:
        return {}


def main():
    now_hkt = datetime.now(HKT)
    win = get_week_window(now_hkt)
    roster = json.loads(SHOWS_FILE.read_text(encoding="utf-8"))["shows"]
    prev_ranks = load_previous_ranks()

    print(f"=== HK TV INDEX Weekly Collector | {win['week_label']} ({win['date_range']}) ===")
    results = []

    for idx, s in enumerate(roster):
        zh_curr, zh_m = fetch_wiki_views("zh.wikipedia", s["zh_wiki"], win["curr_start_str"], win["curr_end_str"])
        zh_prev, _ = fetch_wiki_views("zh.wikipedia", [zh_m] if zh_m else s["zh_wiki"], win["prev_start_str"], win["prev_end_str"])
        yue_curr, yue_m = fetch_wiki_views("zh-yue.wikipedia", s["yue_wiki"], win["curr_start_str"], win["curr_end_str"])
        yue_prev, _ = fetch_wiki_views("zh-yue.wikipedia", [yue_m] if yue_m else s["yue_wiki"], win["prev_start_str"], win["prev_end_str"])

        wiki_curr = zh_curr + yue_curr
        wiki_prev = zh_prev + yue_prev
        wiki_wow = round(((wiki_curr - wiki_prev) / wiki_prev) * 100.0, 1) if wiki_prev >= 50 else None

        news = fetch_gnews_hk(s["news_query"])
        yt = fetch_yt_week_stats(s["yt_query"], s["aliases"])
        lihkg = fetch_lihkg_7d(s.get("lihkg_query", s["title"]), s["aliases"], win["start_ts"], win["end_ts"])

        rec = {
            "id": s["id"],
            "title": s["title"],
            "station": s["station"],
            "category": s["category"],
            "is_long_running": bool(s.get("is_long_running", False)),
            "timeslot": s.get("timeslot", ""),
            "prev_rank": prev_ranks.get(s["id"], None),
            "wiki_zh_7d": zh_curr,
            "wiki_yue_7d": yue_curr,
            "wiki_total_7d": wiki_curr,
            "wiki_wow_pct": wiki_wow,
            **news,
            **yt,
            **lihkg,
            # Threads semi-auto fields (filled in 3 mins by user inside web Studio)
            "threads_top_likes": 0,
            "threads_tier": 0,
            "threads_tag": "",
        }
        results.append(rec)
        print(
            f"[{idx+1:2d}/{len(roster)}] {s['station']:6s} {s['title']:12s} | "
            f"YT={rec['yt_views_7d']:7d} | News={rec['news_articles_7d']:3d} | "
            f"Wiki={wiki_curr:5d}(粵{yue_curr}) | LIHKG={rec['lihkg_posts_7d']:2d}帖/{rec['lihkg_replies_7d']:4d}覆"
        )
        if idx < len(roster) - 1:
            time.sleep(LIHKG_DELAY_SEC)

    # Normalize & compute 4-pillar automated score
    zh_n = log_minmax_normalize([r["wiki_zh_7d"] for r in results])
    yue_n = log_minmax_normalize([r["wiki_yue_7d"] for r in results])
    nv_n = log_minmax_normalize([r["news_articles_7d"] for r in results])
    ns_n = log_minmax_normalize([r["news_sources_7d"] for r in results])
    yv_n = log_minmax_normalize([r["yt_views_7d"] for r in results])
    yc_n = log_minmax_normalize([r["yt_videos_7d"] for r in results])
    lp_n = log_minmax_normalize([r["lihkg_posts_7d"] for r in results])
    lr_n = log_minmax_normalize([r["lihkg_replies_7d"] for r in results])
    lv_n = log_minmax_normalize([r["lihkg_votes_7d"] for r in results])

    for i, r in enumerate(results):
        r["score_wiki"] = round(yue_n[i] * 0.55 + zh_n[i] * 0.45, 1)
        r["score_news"] = round(nv_n[i] * 0.55 + ns_n[i] * 0.45, 1)
        r["score_yt"] = round(yv_n[i] * 0.75 + yc_n[i] * 0.25, 1)
        r["score_lihkg"] = round(lr_n[i] * 0.45 + lp_n[i] * 0.35 + lv_n[i] * 0.20, 1)
        r["score_auto"] = round(
            r["score_yt"] * 0.30 + r["score_news"] * 0.25 + r["score_wiki"] * 0.20 + r["score_lihkg"] * 0.25, 1
        )

    results.sort(key=lambda x: x["score_auto"], reverse=True)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)

    payload = {
        "iso_key": win["iso_key"],
        "week_label": win["week_label"],
        "date_range": win["date_range"],
        "generated_at": now_hkt.strftime("%Y-%m-%d %H:%M HKT"),
        "shows": results,
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    LATEST_FILE.write_text(text, encoding="utf-8")
    (HISTORY_DIR / f"{win['iso_key']}.json").write_text(text, encoding="utf-8")
    print(f"\n[DONE] Saved {len(results)} shows to {LATEST_FILE} and history/{win['iso_key']}.json")


if __name__ == "__main__":
    main()

