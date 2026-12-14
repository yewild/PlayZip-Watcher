#!/usr/bin/env python3
"""
PlayZip 检查脚本（GitHub Actions 运行）
每天检查一次中文站最新游戏列表，对比 snapshot.json，
新上架 / 原地更新 / 404 后恢复的游戏用 Telegram 照片消息通知。
聊天指令（/menu、/schedule、搜游戏）由 Cloudflare Worker 处理，不在这里。

触发：工作流每天在 6 个候选时间（新加坡时间 09:00、12:00、18:00、19:00、20:00、21:00）
各跑一次；脚本自己判断现在是不是 schedule.txt 里定的时间、且距离上次检查是否已满 1 天，
两个条件都满足才真正检查，否则安静退出。这样改推送时间不用改工作流文件。

环境变量：
  TG_BOT_TOKEN、TG_CHAT_ID：Telegram 机器人
  DRY_RUN=1：只检查不推送、不写回（验证用）
  FORCE_RUN=1：跳过时间和 1 天间隔的判断，直接检查
"""

import html
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests

LIST_URL = "https://playzip.com/?l=schinese&sort=latest"
SNAPSHOT_FILE = "snapshot.json"
SCHEDULE_FILE = "schedule.txt"
STATE_FILE = "state.json"
UA = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15"}

TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")
DRY_RUN = os.environ.get("DRY_RUN", "") in ("1", "true", "True")
FORCE_RUN = os.environ.get("FORCE_RUN", "") in ("1", "true", "True")

SGT = timezone(timedelta(hours=8))
CHECK_INTERVAL_DAYS = 1
GATE_WINDOW_MINUTES = 60


def sgt_now():
    return datetime.now(SGT)


def escape_html(text):
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def clean_intro(desc):
    """简介只取第一句，不超过 90 字；没有简介就给一句默认的。"""
    if not desc:
        return "来看看这款游戏。"
    desc = html.unescape(desc)
    desc = re.sub(r"\s*在Playzip\.com免费下载-.*$", "", desc).strip()
    parts = [p.strip() for p in desc.split("。") if p.strip()]
    if not parts:
        return desc[:80]
    first = parts[0] + "。"
    return first if len(first) <= 90 else first[:90] + "…"


def fetch(url, timeout=30):
    resp = requests.get(url, headers=UA, timeout=timeout)
    resp.raise_for_status()
    resp.encoding = "utf-8"
    return resp.text


def parse_detail(gid):
    """抓中文详情页，取版本、大小、dateModified/datePublished、简介、封面图。
    404 会抛 HTTPError，调用方按“游戏下架/打不开”处理。"""
    page = fetch(f"https://playzip.com/game/{gid}?l=schinese")

    def og(prop):
        m = re.search(r'<meta property="og:' + prop + r'" content="([^"]*)"', page)
        return html.unescape(m.group(1)) if m else ""

    version = ""
    m = re.search(r"游戏版本</span>\s*<span[^>]*>(.*?)</span>", page, re.S)
    if m:
        version = re.sub(r"<[^>]+>", "", m.group(1)).strip()
    size = ""
    m = re.search(r"游戏大小</span>\s*<span[^>]*>(.*?)</span>", page, re.S)
    if m:
        size = re.sub(r"<[^>]+>", "", m.group(1)).strip()

    date_modified = ""
    date_published = ""
    jsonld_image = ""
    article_body = ""
    for m in re.finditer(r'<script type="application/ld\+json">(.*?)</script>', page, re.S):
        try:
            d = json.loads(m.group(1))
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        if not date_modified and d.get("dateModified"):
            date_modified = d["dateModified"]
        if not date_published and d.get("datePublished"):
            date_published = d["datePublished"]
        if not article_body and d.get("articleBody"):
            article_body = d["articleBody"]
        img = d.get("image")
        if not jsonld_image and isinstance(img, dict) and img.get("url"):
            jsonld_image = img["url"]

    image = og("image") or jsonld_image
    # 优先用 capsule_616x353 图
    if "capsule_616x353" not in image and "capsule_616x353" in jsonld_image:
        image = jsonld_image

    title = og("title").replace(" 下载", "").strip()
    desc = article_body or og("description")
    return {
        "id": gid,
        "title_cn": title or f"游戏 {gid}",
        "url": f"https://playzip.com/game/{gid}?l=schinese",
        "image": image,
        "size": size,
        "version": version,
        "dateModified": date_modified,
        "datePublished": date_published,
        "desc_cn": desc,
    }


def tg_api(method, payload, timeout=30):
    # 先检查密钥在不在：干跑模式也要验证，不然演练跑通了也证明不了密钥配对了
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        raise RuntimeError("缺少 TG_BOT_TOKEN 或 TG_CHAT_ID")
    if DRY_RUN:
        print(f"[dry-run] Telegram {method}: {json.dumps(payload, ensure_ascii=False)[:300]}")
        return {"ok": True}
    resp = requests.post(
        f"https://api.telegram.org/bot{TG_BOT_TOKEN}/{method}",
        json=payload, timeout=timeout,
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method} 返回 ok:false：{data}")
    return data


def notify_game(game, reason):
    """每个游戏一条照片消息：游戏名 + 一句话简介，下面一个进游戏页按钮。"""
    caption = f"<b>{escape_html(game['title_cn'])}</b>\n{escape_html(clean_intro(game.get('desc_cn', '')))}"
    payload = {
        "chat_id": TG_CHAT_ID,
        "photo": game["image"],
        "caption": caption,
        "parse_mode": "HTML",
        "reply_markup": {"inline_keyboard": [[
            {"text": "🎮 进游戏页", "url": game["url"]},
        ]]},
    }
    last_err = None
    for _ in range(2):
        try:
            tg_api("sendPhoto", payload)
            print(f"[已通知:{reason}] {game['id']} {game['title_cn']}")
            return True
        except Exception as e:
            last_err = e
            print(f"[照片发送失败，重试] {game['id']}：{e}")
            time.sleep(3)
    # 照片两次都失败，退回文字 + 链接，保证通知不丢
    try:
        tg_api("sendMessage", {
            "chat_id": TG_CHAT_ID,
            "text": f"<b>{escape_html(game['title_cn'])}</b>\n{escape_html(clean_intro(game.get('desc_cn', '')))}\n\n<a href=\"{escape_html(game['url'])}\">🎮 进游戏页</a>",
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        })
        print(f"[已通知:文字退回] {game['id']} {game['title_cn']}（照片失败：{last_err}）")
        return True
    except Exception as e:
        print(f"[通知发送失败] {game['id']} {game['title_cn']}：{e}")
        return False


def notify_failure(reason):
    try:
        tg_api("sendMessage", {
            "chat_id": TG_CHAT_ID,
            "text": f"⚠️ 今天的 PlayZip 检查失败了：{reason}",
        })
    except Exception as e:
        print(f"[失败提醒发送失败] {e}")


def notify_push_failures(games):
    """某几款游戏的推送本身发送失败时，发一条提醒说明是哪几款。
    这几款的快照记录不会更新（见 main），明天检查时会自动重试。"""
    lines = [f"⚠️ PlayZip 有 {len(games)} 款游戏推送没成功，明天检查时会自动重试："]
    for game in games:
        lines.append(f"• {game['title_cn']}")
    try:
        tg_api("sendMessage", {
            "chat_id": TG_CHAT_ID,
            "text": "\n".join(lines),
        })
        print(f"[推送失败提醒已发送] {len(games)} 款")
    except Exception as e:
        # 提醒也发不出去（比如 Telegram 本身出问题）就只能记日志；
        # 快照不更新这一步不受影响，明天照样会重试这几款。
        print(f"[推送失败提醒发送失败] {e}")


def should_run():
    """门禁：现在（新加坡时间）是不是定的推送时间、且距上次检查满 1 天。
    手动强制运行时跳过。返回 (是否跑, 原因说明)。"""
    if FORCE_RUN:
        return True, "手动强制运行，跳过门禁"
    try:
        with open(SCHEDULE_FILE, encoding="utf-8") as f:
            scheduled = f.read().strip()
        hh, mm = map(int, scheduled.split(":"))
    except Exception:
        return False, "schedule.txt 读不到或格式不对，不检查"
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            last_check = json.load(f).get("last_check", "")
        last_date = datetime.strptime(last_check, "%Y-%m-%d").date()
    except Exception:
        last_date = None
    now = sgt_now()
    today = now.date()
    scheduled_today = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    delta_min = (now - scheduled_today).total_seconds() / 60
    if not (0 <= delta_min < GATE_WINDOW_MINUTES):
        return False, f"现在是 {now.strftime('%H:%M')}，不是定的推送时间 {scheduled}（30 分钟窗口外），不检查"
    if last_date is not None and (today - last_date).days < CHECK_INTERVAL_DAYS:
        return False, f"上次检查是 {last_check}，还没满 {CHECK_INTERVAL_DAYS} 天，不检查"
    return True, f"时间 {scheduled}、距上次检查已满 {CHECK_INTERVAL_DAYS} 天，开始检查"


def fetch_one(gid):
    """抓一个详情页。返回 (gid, 状态, game, 错误信息)，状态是 ok / 404 / fail。
    放在线程池里跑，几个页面一起抓。"""
    try:
        return gid, "ok", parse_detail(gid), ""
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        if status == 404:
            return gid, "404", None, ""
        return gid, "fail", None, str(e)
    except Exception as e:
        return gid, "fail", None, str(e)


def main():
    run, reason = should_run()
    print(reason)
    if not run:
        return 0

    try:
        page = fetch(LIST_URL)
    except Exception as e:
        msg = f"列表页打不开：{e}"
        print(msg)
        notify_failure(msg)
        return 1

    ids = []
    for m in re.finditer(r"/game/(\d+)", page):
        gid = m.group(1)
        if gid not in ids:
            ids.append(gid)
        if len(ids) >= 30:
            break
    print(f"列表页读到 {len(ids)} 个游戏")

    try:
        with open(SNAPSHOT_FILE, encoding="utf-8") as f:
            snapshot = json.load(f)
    except Exception as e:
        print(f"快照读不到：{e}，按空快照处理")
        snapshot = []
    old_by_id = {g.get("id"): g for g in snapshot if isinstance(g, dict)}

    new_snapshot = []
    to_notify = []  # (game, reason)
    failed = 0
    # 几个详情页一起抓，比一个一个抓快得多；map 按原顺序返回结果
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(fetch_one, ids))
    for gid, status, game, err in results:
        if status == "404":
            # 详情页 404：先记一条空记录，下次恢复了再通知
            print(f"[{gid}] 详情页 404")
            new_snapshot.append({
                "id": gid, "title_cn": "", "url": f"https://playzip.com/game/{gid}?l=schinese",
                "image": "", "size": "", "version": "",
                "dateModified": "", "datePublished": "", "desc_cn": "",
                "error": "HTTP Error 404: Not Found",
            })
            continue
        if status == "fail":
            print(f"[{gid}] 详情页打开失败：{err}")
            failed += 1
            old = old_by_id.get(gid)
            if old is not None:
                # 打不开就保留旧记录，下次不误报“新上架”
                new_snapshot.append(old)
            continue

        new_snapshot.append(game)
        old = old_by_id.get(gid)
        if old is None:
            to_notify.append((game, "新上架"))
        elif old.get("error") or not (old.get("version") or old.get("size") or old.get("dateModified")):
            to_notify.append((game, "恢复上架"))
        elif (game["version"] != old.get("version") or game["size"] != old.get("size")
              or game["dateModified"] != old.get("dateModified")):
            to_notify.append((game, "原地更新"))

    # 大部分详情页都打不开：不更新快照，只发失败提醒
    if failed > len(ids) // 2:
        msg = f"详情页大面积打不开（{failed}/{len(ids)} 个失败），快照没更新"
        print(msg)
        notify_failure(msg)
        return 1

    if not to_notify:
        print("没有新游戏也没有更新，安静")
    push_failed = []
    for game, why in to_notify:
        if not notify_game(game, why):
            push_failed.append(game)

    if push_failed:
        # 推送没成功的游戏不更新快照记录，明天检查时会被重新发现、自动重试；
        # 成功推送的照常更新，不会因为一款失败就全部重推。
        failed_ids = {g["id"] for g in push_failed}
        kept_snapshot = []
        for entry in new_snapshot:
            if entry.get("id") not in failed_ids:
                kept_snapshot.append(entry)
            elif entry["id"] in old_by_id:
                # 原地更新 / 恢复上架推送失败：保留旧记录，
                # 明天对比时版本/大小/更新时间还是对不上，会再通知
                kept_snapshot.append(old_by_id[entry["id"]])
            # 新上架推送失败：不写进快照，明天还会被当成新上架再通知
        new_snapshot = kept_snapshot
        notify_push_failures(push_failed)

    if DRY_RUN:
        print(f"[dry-run] 会通知 {len(to_notify)} 个游戏"
              f"（推送失败 {len(push_failed)} 个），不写回快照")
        return 0

    with open(SNAPSHOT_FILE, "w", encoding="utf-8") as f:
        json.dump(new_snapshot, f, ensure_ascii=False, indent=2)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"last_check": sgt_now().strftime("%Y-%m-%d")}, f, ensure_ascii=False, indent=2)
    print(f"快照已更新，共 {len(new_snapshot)} 个游戏，"
          f"通知成功 {len(to_notify) - len(push_failed)} 个，"
          f"推送失败 {len(push_failed)} 个（明天自动重试）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
