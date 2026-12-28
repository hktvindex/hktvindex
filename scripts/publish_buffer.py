#!/usr/bin/env python3
"""
HK TV Buzz Index — Fully Automated STYLE D Card Renderer & Buffer 3-Platform Publisher
Publishes weekly rankings to Instagram, Threads, and Facebook Page via Buffer GraphQL API.
"""

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HKT = timezone(timedelta(hours=8))
API_URL = "https://api.buffer.com"
UPLOAD_URL = "https://uploads.buffer.com/uploads"
SITE_URL = "https://hktvindex.github.io/hktvindex/index.html"
LIVE_DATA_URL = "https://hktvindex.github.io/hktvindex/data/latest.json"
# Week 51 (Monday 2026-12-14) = ISSUE 01 launch week
ISSUE_01_START = date(2026, 12, 14)


def gql_request(token: str, query: str, variables: dict | None = None) -> dict:
    payload: dict = {"query": query}
    if variables is not None:
        payload["variables"] = variables
    req = urllib.request.Request(
        API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "HKTVBuzzIndex/2.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore")
        raise RuntimeError(f"Buffer GraphQL HTTP {e.code}: {body}") from e


def get_org_and_channels(token: str) -> tuple[str, dict[str, dict]]:
    org_res = gql_request(token, "query { account { id organizations { id name } } }")
    if org_res.get("errors"):
        raise RuntimeError(f"Failed to query Buffer account: {org_res['errors']}")
    orgs = org_res["data"]["account"]["organizations"]
    if not orgs:
        raise RuntimeError("No Buffer organizations found for this API key.")
    org_id = orgs[0]["id"]

    ch_res = gql_request(
        token,
        """
        query GetChannels($oid: OrganizationId!) {
          channels(input: { organizationId: $oid }) {
            id
            name
            displayName
            service
            type
            isDisconnected
          }
        }
        """,
        {"oid": org_id},
    )
    if ch_res.get("errors"):
        raise RuntimeError(f"Failed to list Buffer channels: {ch_res['errors']}")

    by_service: dict[str, dict] = {}
    for ch in ch_res["data"]["channels"]:
        svc = ch["service"]
        if not ch.get("isDisconnected"):
            by_service[svc] = ch
    return org_id, by_service


def upload_image_tus(token: str, org_id: str, file_path: Path) -> str:
    """Upload a PNG/JPG directly to Buffer's tus upload endpoint and return asset ID."""
    data = file_path.read_bytes()
    fn_b64 = base64.b64encode(file_path.name.encode("utf-8")).decode("ascii")
    org_b64 = base64.b64encode(org_id.encode("utf-8")).decode("ascii")
    metadata = f"filename {fn_b64},organizationId {org_b64}"

    req = urllib.request.Request(
        UPLOAD_URL,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Tus-Resumable": "1.0.0",
            "Content-Type": "application/offset+octet-stream",
            "Upload-Length": str(len(data)),
            "Upload-Metadata": metadata,
            "User-Agent": "HKTVBuzzIndex/2.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            res = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore")
        raise RuntimeError(f"Buffer Upload HTTP {e.code}: {body}") from e

    asset_id = res.get("id")
    status = res.get("status")
    if not asset_id:
        raise RuntimeError(f"Unexpected Buffer upload response: {res}")
    if status != "ready":
        for _ in range(6):
            time.sleep(3)
            poll = gql_request(
                token,
                """
                query PollAsset($oid: OrganizationId!, $ids: [AssetId!]!) {
                  assets(input: { organizationId: $oid, ids: $ids }) {
                    edges { node { id status } }
                  }
                }
                """,
                {"oid": org_id, "ids": [asset_id]},
            )
            edges = poll.get("data", {}).get("assets", {}).get("edges", [])
            if edges and edges[0]["node"]["status"] == "ready":
                break
    return asset_id


def resolve_studio_html(explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit)
        if p.exists():
            return p
    root = Path(__file__).resolve().parent.parent
    for candidate in ("studio.html", "index.html"):
        p = root / candidate
        if p.exists() and "function drawCard" in p.read_text(encoding="utf-8", errors="ignore"):
            return p
    raise FileNotFoundError("Could not locate studio.html (or index.html with drawCard) in repository root.")


def load_latest_data(data_source: str | None) -> dict:
    if data_source and Path(data_source).exists():
        return json.loads(Path(data_source).read_text(encoding="utf-8"))
    local_default = Path(__file__).resolve().parent.parent / "data" / "latest.json"
    if not data_source and local_default.exists():
        return json.loads(local_default.read_text(encoding="utf-8"))
    with urllib.request.urlopen(LIVE_DATA_URL, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def compute_issue_label(payload: dict, override: str | None = None) -> tuple[str, str]:
    """Return (card_kicker, short_issue_tag) e.g. ('TV BUZZ INDEX · ISSUE 01', 'ISSUE 01')."""
    if override:
        return override, override
    date_range = payload.get("date_range", "")
    m = re.match(r"(\d{4})\.(\d{2})\.(\d{2})", date_range.strip())
    if m:
        week_mon = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        issue_num = (week_mon - ISSUE_01_START).days // 7 + 1
        if issue_num >= 1:
            tag = f"ISSUE {issue_num:02d}"
            return f"TV BUZZ INDEX · {tag}", tag
    iso = payload.get("iso_key", "").replace("-", " ")
    return f"TV BUZZ INDEX · {iso}", iso


def compute_ranked_shows(payload: dict) -> list[dict]:
    shows = []
    for s in payload.get("shows", []):
        item = dict(s)
        score = item.get("score_auto")
        if score is None:
            score = item.get("total_score", 0.0)
        item["total_score"] = float(score)
        shows.append(item)
    shows.sort(key=lambda x: x["total_score"], reverse=True)
    return shows


def render_style_d_cards(studio_html: Path, data_payload: dict, out_dir: Path, kicker_val: str) -> list[Path]:
    """Render the 3 exact 1080x1350 STYLE D PNG slides using headless Chromium via Playwright."""
    from playwright.sync_api import sync_playwright

    out_dir.mkdir(parents=True, exist_ok=True)
    slides = [("top10", "slide1_top10.png"), ("split", "slide2_split.png"), ("share", "slide3_share.png")]
    out_paths: list[Path] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 1600})
        page.goto(f"file://{studio_html.resolve()}", wait_until="load")
        page.wait_for_function("typeof drawCard === 'function' && typeof renderAll === 'function'")

        page.evaluate(
            """([liveData, kickerText]) => {
                payload = liveData;
                state.mode = 'auto';
                const rangeEl = document.getElementById('card-range');
                if (rangeEl && liveData.date_range) rangeEl.value = liveData.date_range;
                const issueEl = document.getElementById('card-issue');
                if (issueEl && kickerText) issueEl.value = kickerText;
                renderAll();
            }""",
            [data_payload, kicker_val],
        )
        page.wait_for_timeout(300)

        for layout_key, fname in slides:
            data_url = page.evaluate(
                """(lay) => {
                    drawCard(lay);
                    return document.getElementById('rank-canvas').toDataURL('image/png');
                }""",
                layout_key,
            )
            b64_part = data_url.split(",", 1)[1]
            out_file = out_dir / fname
            out_file.write_bytes(base64.b64decode(b64_part))
            out_paths.append(out_file)

        browser.close()
    return out_paths


def _make_hashtag(title: str) -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", "", title)
    return f"#{cleaned}" if cleaned else ""


def build_captions(payload: dict, ranked: list[dict], issue_tag: str, is_test: bool = False) -> dict[str, dict]:
    date_range = payload.get("date_range", "")
    dot = lambda st: "🟢" if st == "TVB" else ("🔵" if st == "ViuTV" else "⚪")
    sums = {"TVB": 0.0, "ViuTV": 0.0, "HOY TV": 0.0}
    for s in ranked:
        if s.get("station") in sums:
            sums[s["station"]] += s["total_score"]
    total = sum(sums.values()) or 1.0
    tvb_pct = sums["TVB"] / total * 100
    viu_pct = sums["ViuTV"] / total * 100
    hoy_pct = sums["HOY TV"] / total * 100

    prefix = "【測試草稿】\n" if is_test else ""
    issue_badge = f"{issue_tag}｜" if issue_tag else ""

    top3_tags = " ".join(filter(None, (_make_hashtag(s["title"]) for s in ranked[:3])))
    top1_title = ranked[0]["title"] if ranked else ""

    top5_lines = "\n".join(
        f"{i+1}. {dot(s['station'])}《{s['title']}》（{s['station']}）{s['total_score']:.1f}"
        for i, s in enumerate(ranked[:5])
    )
    top10_lines = "\n".join(
        f"{i+1:02d}. {dot(s['station'])}《{s['title']}》｜{s['station']}（{s['total_score']:.1f}）"
        for i, s in enumerate(ranked[:10])
    )

    threads_text = (
        f"{prefix}📊 香港電視話題週榜 {issue_badge}{date_range}\n"
        f"不靠單台收視，純用三台公開數據（YT＋港聞＋中粵維基＋連登）同場比拼👇\n\n"
        f"🏆 本週 TOP 5：\n{top5_lines}\n\n"
        f"📺 三台話題佔比：\n"
        f"🟢 TVB {tvb_pct:.1f}% ｜ 🔵 ViuTV {viu_pct:.1f}% ｜ ⚪ HOY TV {hoy_pct:.1f}%\n\n"
        f"《{top1_title}》登頂！你上星期晚晚追緊邊套？留言講下👇"
    )
    if len(threads_text) > 490:
        threads_text = threads_text[:485] + "…"

    threads_reply = f"🔗 完整 TOP 10 互動榜單、三台對比及評分方法：\n{SITE_URL}"

    ig_text = (
        f"{prefix}【香港電視節目話題週榜｜{issue_badge}{date_range}】\n"
        f"只用三台公平公開數據，睇清全港電視節目真實討論熱度 📈\n"
        f"🟢 TVB ｜ 🔵 ViuTV ｜ ⚪ HOY TV\n\n"
        f"🏆 本週綜合 TOP 10：\n{top10_lines}\n\n"
        f"📺 三台本週話題聲量佔比：\n"
        f"• 🟢 TVB：{tvb_pct:.1f}%\n"
        f"• 🔵 ViuTV：{viu_pct:.1f}%\n"
        f"• ⚪ HOY TV：{hoy_pct:.1f}%\n\n"
        f"🔎 公開數據原則（對數標準化，完全不含單台收視）：\n"
        f"1️⃣ YouTube 7 日相關影片觀看\n"
        f"2️⃣ 香港新聞媒體報導量＋不重複媒體數\n"
        f"3️⃣ 中文及粵語維基百科 7 日瀏覽量\n"
        f"4️⃣ LIHKG 連登 7 日帖數、回覆及爆 Post 數\n\n"
        f"🌐 完整互動榜單見主頁簡介連結｜追蹤 @hktvindex 逢星期一 20:30 準時發榜！\n"
        f"{top3_tags} #香港電視 #香港電視話題榜 #TVB #ViuTV #HOYTV #港劇 #香港綜藝"
    )

    fb_text = (
        f"{prefix}📊【香港電視節目話題週榜｜{issue_badge}{date_range}】\n"
        f"全港首個橫跨 TVB、ViuTV 及 HOY TV 三台統一口徑公開數據榜單，完全唔採用單台收視，純粹以 YouTube、香港新聞、維基百科（中／粵文）及連登討論熱度量化本週全城焦點👇\n\n"
        f"🏆 本週綜合 TOP 10：\n{top10_lines}\n\n"
        f"📺 三台本週話題佔比：\n"
        f"🟢 TVB {tvb_pct:.1f}% ｜ 🔵 ViuTV {viu_pct:.1f}% ｜ ⚪ HOY TV {hoy_pct:.1f}%\n\n"
        f"《{top1_title}》成為本週全城話題冠軍！你上星期有追邊套劇或綜藝？留言講下你心目中嘅第一位！\n"
        f"🌐 完整互動榜單及評分方法：{SITE_URL}\n\n"
        f"{top3_tags} #香港電視 #香港電視話題榜 #TVB #ViuTV #HOYTV"
    )

    return {
        "threads": {"text": threads_text, "reply": threads_reply, "topic": re.sub(r"[^\w\u4e00-\u9fff\s]+", "", top1_title).strip() or "香港電視"},
        "instagram": {"text": ig_text},
        "facebook": {"text": fb_text},
    }


def resolve_due_at(due_at_arg: str | None, auto_hkt_hhmm: str | None) -> str:
    if due_at_arg:
        return due_at_arg
    hh, mm = (int(x) for x in (auto_hkt_hhmm or "20:30").split(":"))
    now_hkt = datetime.now(HKT)
    target_hkt = now_hkt.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target_hkt <= now_hkt + timedelta(minutes=5):
        target_hkt = now_hkt + timedelta(minutes=10)
    return target_hkt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def create_buffer_post(
    token: str,
    channel_id: str,
    service: str,
    text: str,
    asset_ids: list[str],
    mode: str,
    due_at: str | None,
    extra: dict,
) -> dict:
    mutation = """
    mutation CreatePost($input: CreatePostInput!) {
      createPost(input: $input) {
        __typename
        ... on PostActionSuccess {
          post {
            id
            status
            dueAt
          }
        }
        ... on MutationError {
          message
        }
      }
    }
    """

    assets = [{"image": {"id": aid}} for aid in asset_ids]
    is_draft = mode == "draft"
    share_mode = "addToQueue" if is_draft else ("customScheduled" if mode == "schedule" else "shareNow")

    metadata: dict = {}
    if service == "instagram":
        metadata["instagram"] = {"type": "post", "shouldShareToFeed": True}
    elif service == "facebook":
        metadata["facebook"] = {"type": "post"}
    elif service == "threads":
        th_meta: dict = {"type": "post"}
        if extra.get("topic"):
            th_meta["topic"] = extra["topic"]
        if extra.get("reply"):
            th_meta["thread"] = [{"text": extra["reply"], "assets": []}]
        metadata["threads"] = th_meta

    post_input: dict = {
        "channelId": channel_id,
        "text": text,
        "assets": assets,
        "schedulingType": "automatic",
        "mode": share_mode,
        "needsApproval": False,
        "saveToDraft": is_draft,
        "metadata": metadata,
    }
    if mode == "schedule":
        post_input["dueAt"] = due_at

    res = gql_request(token, mutation, {"input": post_input})
    if res.get("errors"):
        raise RuntimeError(f"[{service}] GraphQL errors: {res['errors']}")
    outcome = res["data"]["createPost"]
    if outcome.get("__typename") != "PostActionSuccess":
        raise RuntimeError(f"[{service}] Buffer rejected post ({outcome.get('__typename')}): {outcome.get('message')}")
    return outcome["post"]


def main() -> None:
    parser = argparse.ArgumentParser(description="Render STYLE D cards & publish HK TV Buzz Index via Buffer.")
    parser.add_argument("--mode", choices=["draft", "schedule", "now", "skip"], default="draft")
    parser.add_argument("--due-at", default=None, help="Explicit UTC ISO8601 timestamp for --mode schedule")
    parser.add_argument("--auto-schedule-hkt", default="20:30", help="Target HKT time (HH:MM) when --mode schedule and --due-at omitted")
    parser.add_argument("--data", default=None, help="Path to local latest.json")
    parser.add_argument("--studio", default=None, help="Path to studio.html")
    parser.add_argument("--out-dir", default="cards", help="Directory to save rendered PNG slides")
    parser.add_argument("--no-images", action="store_true", help="Skip image rendering & upload")
    parser.add_argument("--test-label", action="store_true", help="Prefix captions with 【測試草稿】")
    parser.add_argument("--issue", default=None, help="Custom kicker header, e.g. 'TV BUZZ INDEX · ISSUE 01'")
    parser.add_argument("--services", default="instagram,threads,facebook", help="Comma-separated services")
    parser.add_argument("--force", action="store_true", help="Publish even if iso_key already recorded in data/published_weeks.json")
    args = parser.parse_args()

    if args.mode == "skip":
        print("[SKIP] publish_mode=skip requested. Exiting cleanly.")
        return

    token = os.environ.get("BUFFER_API_KEY", "").strip()
    if not token:
        print("[WARN] BUFFER_API_KEY secret is not set — skipping Buffer social publishing (website data still updated).")
        return

    payload = load_latest_data(args.data)
    iso_key = payload.get("iso_key", "unknown")
    ranked = compute_ranked_shows(payload)
    kicker_val, issue_tag = compute_issue_label(payload, args.issue)

    root_dir = Path(__file__).resolve().parent.parent
    pub_log_path = root_dir / "data" / "published_weeks.json"
    pub_log: dict = {}
    if pub_log_path.exists():
        try:
            pub_log = json.loads(pub_log_path.read_text(encoding="utf-8"))
        except Exception:
            pub_log = {}

    if args.mode in ("schedule", "now") and not args.force and iso_key in pub_log:
        print(f"[GUARD] {iso_key} was already published/scheduled ({pub_log[iso_key].get('published_at')}). Pass --force to override.")
        return

    print(f"1. Connecting to Buffer GraphQL API for {iso_key} ({issue_tag})...")
    org_id, channels = get_org_and_channels(token)
    for svc, ch in channels.items():
        print(f"   - {svc:10s}: {ch['displayName']} (id={ch['id']})")

    asset_ids: list[str] = []
    if not args.no_images:
        studio_path = resolve_studio_html(args.studio)
        out_dir = Path(args.out_dir) if Path(args.out_dir).is_absolute() else (root_dir / args.out_dir)
        print(f"\n2. Rendering 3 STYLE D 1080x1350 PNG slides from {studio_path.name} ({kicker_val})...")
        png_paths = render_style_d_cards(studio_path, payload, out_dir, kicker_val=kicker_val)
        for p in png_paths:
            print(f"   Rendered: {p} ({p.stat().st_size:,} bytes)")

        upload_token = os.environ.get("BUFFER_UPLOAD_KEY", "").strip() or token
        print("\n3. Uploading 3 PNG slides to Buffer media server...")
        for p in png_paths:
            aid = upload_image_tus(upload_token, org_id, p)
            print(f"   Uploaded {p.name} -> asset_id={aid}")
            asset_ids.append(aid)

    due_at = resolve_due_at(args.due_at, args.auto_schedule_hkt) if args.mode == "schedule" else None
    captions = build_captions(payload, ranked, issue_tag=issue_tag, is_test=args.test_label)
    target_services = [s.strip() for s in args.services.split(",") if s.strip()]

    print(f"\n4. Creating Buffer posts (mode={args.mode}, dueAt={due_at})...")
    results = {}
    for svc in target_services:
        ch = channels.get(svc)
        if not ch:
            print(f"   [SKIP] No connected channel for '{svc}'")
            continue
        cap = captions[svc]
        post = create_buffer_post(
            token=token,
            channel_id=ch["id"],
            service=svc,
            text=cap["text"],
            asset_ids=asset_ids,
            mode=args.mode,
            due_at=due_at,
            extra=cap,
        )
        results[svc] = post
        print(f"   [OK] {svc:10s} -> post_id={post['id']} status={post['status']} dueAt={post.get('dueAt')}")

    if args.mode in ("schedule", "now") and results:
        pub_log[iso_key] = {
            "issue": issue_tag,
            "mode": args.mode,
            "due_at": due_at,
            "published_at": datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT"),
            "posts": {k: v["id"] for k, v in results.items()},
        }
        pub_log_path.parent.mkdir(parents=True, exist_ok=True)
        pub_log_path.write_text(json.dumps(pub_log, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n[LOG] Recorded {iso_key} in {pub_log_path} to prevent duplicate posts.")


if __name__ == "__main__":
    main()
