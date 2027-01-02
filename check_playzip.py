#!/usr/bin/env python3
"""
PlayZip 检查脚本（GitHub Actions 运行）
每天检查一次中文站最新游戏列表，对比 snapshot.json，
新上架 / 原地更新 / 404 后恢复的游戏用 Telegram 照片消息通知：
只有一款时单张大图卡；多款时封面拼成一张图合并成一条，配文清单点游戏名进游戏页。
聊天指令（/menu、/schedule、搜游戏）由 Cloudflare Worker 处理，不在这里。

触发：工作流每天在 6 个候选时间（新加坡时间 09:07、12:07、18:07、19:07、20:07、21:07，
故意避开整点排队）各跑一次作备用；准时触发由 Cloudflare Worker 整点叫醒。脚本自己判断 schedule.txt 里定的那个班次查过没有，没查过才真正检查，
查过了安静退出。GitHub 迟到多久都算这个班次的，不会漏查；改推送时间不用改工作流文件。
失败（推送失败或检查失败）不发 Telegram 提醒老大，改在仓库留 push_failure.json 标记，
守门脚本每天瞄到标记会叫醒 Muse 处理；检查恢复正常时标记自动清除。

环境变量：
  TG_BOT_TOKEN、TG_CHAT_ID：Telegram 机器人
  DRY_RUN=1：只检查不推送、不写回（验证用）
  FORCE_RUN=1：跳过门禁直接检查（手动运行时工作流自动带上）
"""

import html
import io
import json
import math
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
MARKER_FILE = "push_failure.json"
UA = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15"}

TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")
DRY_RUN = os.environ.get("DRY_RUN", "") in ("1", "true", "True")
FORCE_RUN = os.environ.get("FORCE_RUN", "") in ("1", "true", "True")

SGT = timezone(timedelta(hours=8))


def sgt_now():
    return datetime.now(SGT)


def escape_html(text):
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def clean_intro(desc, limit=90):
    """简介只取第一句，不超过 limit 字；没有简介就给一句默认的。"""
    if not desc:
        return "来看看这款游戏。"
    desc = html.unescape(desc)
    desc = re.sub(r"\s*在Playzip\.com免费下载-.*$", "", desc).strip()
    parts = [p.strip() for p in desc.split("。") if p.strip()]
    if not parts:
        return desc[:limit]
    first = parts[0] + "。"
    return first if len(first) <= limit else first[:limit] + "…"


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


def digest_caption(games, total=None, part=None, parts=None):
    """合并消息的配文：编号清单，游戏名带链接点进游戏页。
    Telegram 配文上限 1024 字（按解析后文字算），简介逐档截短保底不超；
    实在装不下就连游戏名一起截，链接不受影响。分多条时标题标总款数和第几条。"""
    total = total or len(games)
    part_mark = f"（{part}/{parts}）" if parts and parts > 1 else ""
    header_plain = f"🎮 今日更新 {total} 款{part_mark}，点游戏名进游戏页"
    for limit in (90, 60, 40, 25, 0):
        lines = [f"🎮 <b>今日更新 {total} 款{part_mark}</b>，点游戏名进游戏页"]
        plain_len = len(header_plain)
        for i, game in enumerate(games, 1):
            intro = clean_intro(game.get("desc_cn", ""), limit) if limit else ""
            plain_len += len(f"\n{i}. {game['title_cn']}") + (len(f" — {intro}") if intro else 0)
            line = f'{i}. <a href="{escape_html(game["url"])}"><b>{escape_html(game["title_cn"])}</b></a>'
            if intro:
                line += f" — {escape_html(intro)}"
            lines.append(line)
        if plain_len <= 1000:
            return "\n".join(lines)
    # 游戏名本身就超长时的保底：截名保链接
    budget = max(10, (1000 - len(header_plain)) // len(games) - 5)
    lines = [f"🎮 <b>今日更新 {total} 款{part_mark}</b>，点游戏名进游戏页"]
    for i, game in enumerate(games, 1):
        title = game["title_cn"]
        if len(title) > budget:
            title = title[:budget] + "…"
        lines.append(f'{i}. <a href="{escape_html(game["url"])}"><b>{escape_html(title)}</b></a>')
    return "\n".join(lines)


def build_collage(games):
    """把封面拼成一张网格图，左上角编号与配文清单对应。
    单张封面下载失败就留灰格子，不拖垮整条；全部失败返回 None 走文字退回。"""
    from PIL import Image, ImageDraw, ImageFont

    # 列数越少每张封面在手机上越大：2-3 款单列全宽，4 款以上两列（九宫格三列太小）
    cols = 1 if len(games) <= 3 else 2
    rows = math.ceil(len(games) / cols)
    cell_w, cell_h, gap = 616, 353, 6
    canvas = Image.new("RGB", (cols * cell_w + (cols + 1) * gap,
                               rows * cell_h + (rows + 1) * gap), (24, 24, 24))
    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.truetype("DejaVuSans-Bold.ttf", 40)
    except Exception:
        try:
            font = ImageFont.load_default(size=40)
        except Exception:
            font = ImageFont.load_default()
    ok = 0
    for idx, game in enumerate(games):
        x = gap + (idx % cols) * (cell_w + gap)
        y = gap + (idx // cols) * (cell_h + gap)
        if cols == 2 and idx == len(games) - 1 and len(games) % 2 == 1:
            x = (canvas.width - cell_w) // 2  # 最后一张单数居中，不留半边空
        img = None
        if game.get("image"):
            try:
                resp = requests.get(game["image"], headers=UA, timeout=15)
                resp.raise_for_status()
                img = Image.open(io.BytesIO(resp.content)).convert("RGB")
            except Exception as e:
                print(f"[封面下载失败] {game['id']} {game['title_cn']}：{e}")
        if img is None:
            img = Image.new("RGB", (cell_w, cell_h), (45, 45, 45))
        else:
            ok += 1
            # 中心裁到封面比例再缩放，不拉变形
            ratio = cell_w / cell_h
            w, h = img.size
            if w / h > ratio:
                new_w = int(h * ratio)
                img = img.crop(((w - new_w) // 2, 0, (w - new_w) // 2 + new_w, h))
            else:
                new_h = int(w / ratio)
                img = img.crop((0, (h - new_h) // 2, w, (h - new_h) // 2 + new_h))
            img = img.resize((cell_w, cell_h), Image.LANCZOS)
        canvas.paste(img, (x, y))
        label = str(idx + 1)
        draw.rounded_rectangle([x + 10, y + 10, x + 82, y + 70], radius=12,
                               fill=(20, 20, 20), outline=(255, 255, 255), width=3)
        box = draw.textbbox((0, 0), label, font=font)
        draw.text((x + 46 - (box[2] - box[0]) / 2 - box[0],
                   y + 40 - (box[3] - box[1]) / 2 - box[1]),
                  label, font=font, fill=(255, 255, 255))
    if not ok:
        return None
    buf = io.BytesIO()
    canvas.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def tg_send_photo(photo_bytes, caption):
    """上传本地拼图发照片消息（sendPhoto 的文件上传形式）。"""
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        raise RuntimeError("缺少 TG_BOT_TOKEN 或 TG_CHAT_ID")
    if DRY_RUN:
        print(f"[dry-run] Telegram sendPhoto 拼图 {len(photo_bytes)} 字节，配文 {len(caption)} 字")
        return {"ok": True}
    resp = requests.post(
        f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendPhoto",
        data={"chat_id": TG_CHAT_ID, "caption": caption, "parse_mode": "HTML"},
        files={"photo": ("digest.jpg", photo_bytes, "image/jpeg")},
        timeout=60,
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram sendPhoto 返回 ok:false：{data}")
    return data


def notify_digest(items, total=None, part=None, parts=None):
    """多款游戏合并一条：拼图 + 编号清单，点游戏名进游戏页，不挂按钮。
    整条成功才算通知到；拼图或发送失败退回纯文字清单，保证通知不丢。"""
    games = [g for g, _ in items]
    caption = digest_caption(games, total=total, part=part, parts=parts)
    collage = None
    try:
        collage = build_collage(games)
    except Exception as e:
        print(f"[拼图失败，退回文字] {e}")
    last_err = None
    if collage:
        for _ in range(2):
            try:
                tg_send_photo(collage, caption)
                for game, why in items:
                    print(f"[已通知:{why}] {game['id']} {game['title_cn']}（合并一条）")
                return True
            except Exception as e:
                last_err = e
                print(f"[合并照片发送失败，重试] {e}")
                time.sleep(3)
    try:
        tg_api("sendMessage", {
            "chat_id": TG_CHAT_ID,
            "text": caption,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        })
        for game, why in items:
            print(f"[已通知:{why}] {game['id']} {game['title_cn']}（合并文字退回）")
        return True
    except Exception as e:
        print(f"[合并通知发送失败] {e}（照片错误：{last_err}）")
        return False


def write_failure_marker(kind, detail, games=None):
    """失败不发 Telegram 提醒老大，改在仓库留标记，
    守门脚本每天瞄到标记会叫醒 Muse 处理，修好后汇报老大。"""
    marker = {
        "time": sgt_now().isoformat(timespec="seconds"),
        "type": kind,
        "detail": detail,
        "games": games or [],
    }
    print(f"[失败标记] {kind}：{detail}")
    if DRY_RUN:
        print(f"[dry-run] 会写失败标记 {MARKER_FILE}，不真写")
        return
    with open(MARKER_FILE, "w", encoding="utf-8") as f:
        json.dump(marker, f, ensure_ascii=False, indent=2)


def clear_failure_marker():
    """检查恢复正常就清掉自己留的标记，免得守门脚本重复叫醒。
    准时触发失败的标记不清：备用触发查干净了不代表准时触发修好了，
    留着等 Muse 处理完再清。"""
    if DRY_RUN:
        return
    try:
        with open(MARKER_FILE, encoding="utf-8") as f:
            if json.load(f).get("type") == "trigger_failure":
                print("准时触发失败标记保留，等 Muse 处理")
                return
    except FileNotFoundError:
        return
    except Exception:
        pass  # 标记读不懂就当垃圾清掉
    try:
        os.remove(MARKER_FILE)
        print("失败标记已清除")
    except FileNotFoundError:
        pass


def parse_last_check(text):
    """state.json 里的上次检查时间。新格式带时分秒，旧格式只有日期（按当天零点算）。"""
    try:
        dt = datetime.fromisoformat(text)
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SGT)
    return dt


def should_run():
    """门禁：每天定的时间是一个班次。最近一个班次还没查过，就查；查过了就跳过。
    GitHub 迟到多久都算这个班次的，不会因为迟到漏查；迟到过半夜补的是昨天班次，
    今晚照常。手动运行跳过门禁。返回 (是否跑, 原因说明)。"""
    if FORCE_RUN:
        return True, "手动运行，跳过门禁，直接检查"
    try:
        with open(SCHEDULE_FILE, encoding="utf-8") as f:
            scheduled = f.read().strip()
        hh, mm = map(int, scheduled.split(":"))
    except Exception:
        return False, "schedule.txt 读不到或格式不对，不检查"
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            last_dt = parse_last_check(json.load(f).get("last_check", ""))
    except Exception:
        last_dt = None
    now = sgt_now()
    slot = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if now < slot:
        slot -= timedelta(days=1)
    if last_dt is not None and last_dt >= slot:
        return False, (f"{slot.strftime('%m-%d %H:%M')} 这个班次已经查过了"
                       f"（上次 {last_dt.strftime('%m-%d %H:%M')}），不重复查")
    return True, f"{slot.strftime('%m-%d %H:%M')} 这个班次还没查，开始检查"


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
        write_failure_marker("check_failure", msg)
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

    # 大部分详情页都打不开：不更新快照，只留失败标记
    if failed > len(ids) // 2:
        msg = f"详情页大面积打不开（{failed}/{len(ids)} 个失败），快照没更新"
        print(msg)
        write_failure_marker("check_failure", msg)
        return 1

    if not to_notify:
        print("没有新游戏也没有更新，安静")
    push_failed = []
    if len(to_notify) == 1:
        game, why = to_notify[0]
        if not notify_game(game, why):
            push_failed.append(game)
    elif to_notify:
        # 多款合并一条，每条最多 9 款拼九宫格；超过就分条并均衡分（如 12 款分 6+6）
        chunk_count = math.ceil(len(to_notify) / 9)
        per = math.ceil(len(to_notify) / chunk_count)
        chunks = [to_notify[start:start + per] for start in range(0, len(to_notify), per)]
        for idx, chunk in enumerate(chunks, 1):
            if not notify_digest(chunk, total=len(to_notify), part=idx, parts=len(chunks)):
                push_failed.extend(g for g, _ in chunk)

    if DRY_RUN:
        print(f"[dry-run] 会通知 {len(to_notify)} 个游戏，不写回快照")
        return 0

    if push_failed:
        # 推送失败的游戏不更新记录：旧记录留着（新游戏就先不记），
        # 明天检查时还会认出它没推过，自动重试；再在仓库留失败标记
        failed_ids = {g["id"] for g in push_failed}
        kept = []
        for entry in new_snapshot:
            if entry.get("id") in failed_ids:
                old = old_by_id.get(entry["id"])
                if old is not None:
                    kept.append(old)
                # 新游戏推送失败：先不记，明天还当新游戏重试
            else:
                kept.append(entry)
        new_snapshot = kept
        write_failure_marker(
            "push_failure",
            f"有 {len(push_failed)} 个游戏推送失败，明天会自动重试",
            [{"id": g["id"], "title": g["title_cn"]} for g in push_failed],
        )
    else:
        clear_failure_marker()

    with open(SNAPSHOT_FILE, "w", encoding="utf-8") as f:
        json.dump(new_snapshot, f, ensure_ascii=False, indent=2)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"last_check": sgt_now().isoformat(timespec="seconds")}, f, ensure_ascii=False, indent=2)
    print(f"快照已更新，共 {len(new_snapshot)} 个游戏，通知了 {len(to_notify) - len(push_failed)} 个"
          + (f"，{len(push_failed)} 个推送失败明天重试" if push_failed else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
