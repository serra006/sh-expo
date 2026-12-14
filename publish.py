# -*- coding: utf-8 -*-
"""发布层：质量闸门 -> 增量比对 -> 产出 App 可拉取的 latest.json / manifest.json。

设计要点：
  1. 坏数据绝不覆盖好数据。任何一个源突然归零、或总量骤降，都要整体判失败。
  2. version 由 events 与 calendar 的内容决定，内容没变 App 就不用重新下载。
  3. 发布目标可插拔：默认写本地 public/（供 GitHub 托管），配了 R2 环境变量就额外上传。
"""
import argparse
import collections
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
CST = timezone(timedelta(hours=8))

# GitHub Actions 会自动注入 GITHUB_REPOSITORY；本地跑时用默认值。
# 端点表随 manifest 下发给 App，以后加 R2 / 换域名都不用改客户端。
REPO = os.environ.get("GITHUB_REPOSITORY", "serra006/sh-expo")
OWNER = REPO.split("/")[0]
NAME = REPO.split("/")[-1]
PAGES_BASE = "https://%s.github.io/%s/public" % (OWNER, NAME)
ENDPOINTS = [
    PAGES_BASE,
    "https://cdn.jsdelivr.net/gh/%s@main/public" % REPO,
    "https://raw.githubusercontent.com/%s/main/public" % REPO,
]


def stamp():
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")


def today_str():
    return datetime.now(CST).strftime("%Y-%m-%d")


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def canon(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def dump(path, obj, pretty=False):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        if pretty:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        else:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")


def atomic_sources(e):
    """把 source 拆成真实数据源。merge() 会给两边都命中的条目拼出
    「GOV+SNIEC」这类组合标签，它不是站点，只是两份名单重名的结果。"""
    out = []
    for s in str(e.get("source") or "?").split("+"):
        s = s.strip()
        if s and s not in out:
            out.append(s)
    return out


def source_counts(events):
    """按真实站点计数（组合标签拆开算）。

    闸门原来直接 Counter(e["source"])，把「GOV+SNIEC」当成第四个数据源：
    2026-12-12 起连续三天，两份名单恰好没有重名场次，这个组合标签从 8 场变成 0 场，
    被闸门判成「站点改版」拦下整天发布，线上数据停在 12-11，那批 12-11/12-12
    结束的展会就一直在 App 里挂着。组合标签消失不是故障，真实站点归零才是。
    """
    c = collections.Counter()
    for e in events:
        c.update(atomic_sources(e))
    return dict(c)


def _date(s):
    try:
        return datetime.strptime(str(s or "")[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def end_date(e):
    """条目的结束日期；缺 end 用 start；都没有或格式不对返回 None。"""
    return _date(e.get("end") or e.get("start"))


def drop_expired(events, today=None):
    """按日期剔除已结束的场次，并就地校正 status。

    fetch.py 抓取时已经过滤过一次，但那是「抓取那一刻」的判断：
      - 抓取失败或被闸门拦下时，上一版数据里的旧场次会一直挂在 App 里；
      - 数据源偶尔把已结束的排期仍标成 ongoing；
      - App 端离线缓存几天后，本地那份也是旧的。
    所以发布层再兜一道：end（没有则 start）早于今天的直接丢，日期缺失/畸形的不丢，
    宁可在列表上多待一天，也不误删。
    """
    today = today or datetime.now(CST).date()
    kept, dropped = [], []
    for e in events:
        end = end_date(e)
        if end is None:
            kept.append(e)
            continue
        if end < today:
            dropped.append(e.get("name", "?"))
            continue
        st = _date(e.get("start"))
        if st is not None:
            e["status"] = "ongoing" if st <= today <= end else "upcoming"
        kept.append(e)
    return kept, dropped


# ---------------------------------------------------------------- 公众号名称清洗
# 出过的事故：某场大会的报名通道写的是「官方公告二维码」（说的是入口形式，不是账号名），
# App 却把它当公众号名显示成「公众号：官方公告二维码」+「复制名称」。
# 所以这里做一次归一：剥掉「微信公众号」这类后缀，纯描述性文字判空。
WECHAT_JUNK = re.compile(
    r"二维码|扫码|扫一扫|公告|官网|网址|链接|通知|原文|待定|未知|暂无"
    r"|^无$|^-+$|^官方$|^微信$|^公众号$|请在微信")
WECHAT_SUFFIX = re.compile(r"(的)?(官方)?(微信)?公众号$|官方微信$|微信号$")


def clean_wechat(w):
    """返回清洗后的 wechat dict，或 None（表示「这不是一个可用账号名」）。"""
    if not isinstance(w, dict):
        return None
    name = str(w.get("name") or "").strip()
    if not name:
        return None
    # 先剥后缀：「地瓜机器人微信公众号」→「地瓜机器人」
    stripped = WECHAT_SUFFIX.sub("", name).strip(" ·-—、,，")
    # 剥完只剩描述性文字，或原文本身就是「官方公告二维码」这类，一律判空
    if not stripped or len(stripped) < 2 or WECHAT_JUNK.search(stripped):
        return None
    out = dict(w)
    out["name"] = stripped
    return out


def sanitize_wechat(events):
    """就地清洗所有 admit / channels 上的 wechat，返回改动条数。

    展会与大会一起洗：fetch.py 的规则文案也可能写出「微信小程序「xxx」」之外的形态，
    放在发布层统一兜底，比在每个数据源里各写一遍更不容易漏。
    """
    changed = 0
    for e in events:
        a = e.get("admit") or {}
        holders = [a] + list(a.get("channels") or [])
        for h in holders:
            if "wechat" not in h:
                continue
            before = h.get("wechat")
            if not before:
                continue
            after = clean_wechat(before)
            if after != before:
                h["wechat"] = after
                changed += 1
    return changed


UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# 这两个字段每天探测都会变，不能进 version，否则 App 会天天下载一份没变的数据
VOLATILE_KEYS = ("link_status", "link_checked")


def stable_events(events):
    """算 version 时剔除易变的探测结果，保证「内容没变就不重新下载」。"""
    out = []
    for e in events:
        sg = e.get("signup")
        if sg and any(k in sg for k in VOLATILE_KEYS):
            e = dict(e)
            e["signup"] = {k: v for k, v in sg.items() if k not in VOLATILE_KEYS}
        out.append(e)
    return out


def probe_links(events, timeout=5):
    """探测开发者大会的报名链接，只把明确的 404/410 标成 dead。

    宁可不标也不能误标：超时、403 反爬、405 不支持 HEAD 一律记 unknown。
    把能打开的页面标成「已失效」，比不检测更糟。
    """
    import ssl
    import urllib.error
    import urllib.request

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    checked = today_str()
    stats = {"ok": 0, "dead": 0, "unknown": 0}

    def hit(url, method):
        req = urllib.request.Request(url, method=method, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return r.status

    for e in events:
        if e.get("kind_type") != "dev":
            continue
        sg = e.get("signup") or {}
        url = sg.get("url")
        if not url:
            continue

        state = "unknown"
        try:
            state = "ok" if hit(url, "HEAD") < 400 else "unknown"
        except urllib.error.HTTPError as ex:
            if ex.code in (404, 410):
                state = "dead"
            elif ex.code in (405, 501):
                # 站点不支持 HEAD，退回 GET 再确认一次
                try:
                    state = "ok" if hit(url, "GET") < 400 else "unknown"
                except urllib.error.HTTPError as ex2:
                    state = "dead" if ex2.code in (404, 410) else "unknown"
                except Exception:
                    state = "unknown"
        except Exception:
            state = "unknown"

        # 状态没变就不刷新日期，避免无意义地改数据
        if sg.get("link_status") != state:
            sg["link_checked"] = checked
        sg["link_status"] = state
        stats[state] += 1
        if state == "dead":
            print("[WARN] 报名链接失效：%s -> %s" % (str(e.get("name"))[:24], url))

    return stats


def merge_dev(payload):
    """把人工维护的开发者大会并入展会数据。

    放在发布层而不是 fetch.py：这类活动没有稳定的机器可读源，靠人工清单维护，
    和展会抓取是两条完全独立的链路，混在一起改反而容易互相牵连。

    data/dev_events.json 是开发者大会的唯一真源，因此：
      - 清单里改过的活动（改期、换报名链接、改文案）要能覆盖旧版本，否则改了不生效；
      - 清单里已过期或已删掉的活动要从结果里清掉，否则会一直挂在列表上。
    展会数据原样保留，只按 id 覆盖 kind_type=="dev" 的条目，不会误伤展会。
    """
    path = os.path.join(ROOT, "data", "dev_events.json")
    if not os.path.exists(path):
        return 0, []
    try:
        doc = load(path)
        devs = doc.get("events") or []
    except (ValueError, OSError) as e:
        print("[WARN] dev_events.json 读取失败，跳过开发者大会：%s" % e)
        return 0, []

    today = datetime.now(CST).date()

    def status_of(e):
        try:
            s = datetime.strptime(str(e.get("start"))[:10], "%Y-%m-%d").date()
            en = datetime.strptime(str(e.get("end") or e.get("start"))[:10], "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return "upcoming"
        if today < s:
            return "upcoming"
        return "past" if today > en else "ongoing"

    # 年度大会日历：只有月份、没有确切日期，不能进 events（events 必须有 start/end），
    # 单独挂在 payload.calendar 上，由 App 在「开发者大会」栏里作为全年日历展示。
    cal = doc.get("calendar") or []
    if cal:
        payload["calendar"] = sorted(cal, key=lambda c: (int(c.get("month") or 99),
                                                         c.get("name") or ""))
    else:
        payload.pop("calendar", None)

    events = payload.get("events") or []
    dropped = []

    # 先按清单算出「该保留哪些、各自是什么状态」
    keep, order = {}, []
    for e in devs:
        st = status_of(e)
        if st == "past":
            dropped.append(e.get("name", "?"))
            continue
        e["status"] = st
        e["kind_type"] = "dev"
        keep[e.get("id")] = e
        order.append(e.get("id"))

    # 原有数据里凡是 dev，一律以清单为准：清单有的按清单覆盖，清单没有的直接丢弃
    merged, placed = [], set()
    for e in events:
        if e.get("kind_type") != "dev":
            merged.append(e)
            continue
        eid = e.get("id")
        if eid in keep and eid not in placed:
            merged.append(keep[eid])
            placed.add(eid)

    # 新增的按清单顺序追加到末尾
    fresh = [keep[i] for i in order if i not in placed]
    merged.extend(fresh)

    payload["events"] = merged
    payload["count"] = len(merged)
    return len(fresh), dropped


def validate(payload, prev, min_ratio, min_count, max_age_hours):
    """返回问题列表；空列表表示可以发布。"""
    problems = []
    events = payload.get("events") or []
    n = len(events)

    # fetch.py 静默失败时不会改写文件，旧数据会被当成新数据发布，这里按时间戳拦住
    try:
        t = datetime.strptime((payload.get("updated") or "")[:19],
                              "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST)
        age_h = (datetime.now(CST) - t).total_seconds() / 3600.0
        if age_h > max_age_hours:
            problems.append("数据时间过旧：%.1f 小时前（上限 %s 小时），疑似抓取失败"
                            % (age_h, max_age_hours))
        elif age_h < -1:
            problems.append("数据时间晚于当前时间，检查时区设置")
    except ValueError:
        problems.append("updated 字段缺失或格式异常")

    if n < min_count:
        problems.append("场次过少：%d 条，低于下限 %d" % (n, min_count))

    for e in events:
        if not all(e.get(k) for k in ("id", "name", "start")):
            problems.append("存在缺少 id / name / start 的条目")
            break

    today = today_str()
    if not any(e.get("status") in ("upcoming", "ongoing") or
               (e.get("end", "") or "") >= today for e in events):
        problems.append("没有任何未结束的展会，疑似只抓到了历史数据")

    if prev:
        # 基线也用「今天还活着的」上一版条数：展会多为 1~3 天排期，直接拿包含
        # 已结束场次的旧 count 比，会在周末集中撤展那天误报「场次骤降」。
        today_d = datetime.now(CST).date()
        pe = prev.get("events") or []
        pn = sum(1 for e in pe
                 if (end_date(e) is None or end_date(e) >= today_d))
        if pn and n < pn * min_ratio:
            problems.append("场次骤降：%d → %d（低于 %d%%），拒绝覆盖上一版"
                            % (pn, n, int(min_ratio * 100)))
        # 真实站点是否整体抓空，看 fetch 的原始抓取条数（raw_sources），不看合并后的 active：
        # SNIEC 只挂近两个月排期，展会结束的那几天 active 里天然是 0 场，不是站点改版。
        # 上一版还没带 raw_sources（旧格式）时跳过这项，不误判。
        pr = prev.get("raw_sources") or {}
        cr = payload.get("raw_sources") or {}
        if pr and cr:
            for src, cnt in pr.items():
                if cnt >= 3 and cr.get(src, 0) == 0:
                    problems.append("数据源 %s 原始抓取从 %d 条变成 0 条，疑似站点改版"
                                    % (src, cnt))

    return problems


# 界面「新」标记的保留天数：条目首次出现后 N 天内打标，之后自动淡出。
# 这个值随 latest.json 下发（new_tag_days），改窗口不必重新打包 APK。
NEW_TAG_DAYS = 7


def mark_first_seen(events, prev):
    """给每条活动算「首次出现日期」first_seen，供 App 打「新」标记。

    逐条规则：
      - 上一版 latest.json 里已有该 id 且带 first_seen → 沿用（不会每天重置）
      - 上一版有该 id 但没 first_seen → 记为窗口外（本逻辑上线第一天 / 旧数据）
      - 上一版里没有该 id → 记今天（真正的新条目）
      - 完全没有上一版（首次发布）→ 全部记为窗口外，避免满屏「新」

    返回新列表，不修改传入的 events —— payload 之后还要写快照，
    展示字段不该混进源数据。
    """
    today = datetime.now(CST).date()
    legacy = (today - timedelta(days=NEW_TAG_DAYS + 1)).isoformat()  # 一定在窗口外
    have_prev = bool(prev)
    prev_seen = {}
    for e in (prev or {}).get("events") or []:
        eid = e.get("id")
        if eid:
            # 旧版 latest.json 没有 first_seen 时用 legacy 兜底，避免升级日全屏「新」
            prev_seen[eid] = e.get("first_seen") or legacy

    out = []
    for e in events:
        d = dict(e)
        eid = d.get("id")
        if eid:
            if not have_prev:
                d["first_seen"] = legacy
            elif eid in prev_seen:
                d["first_seen"] = prev_seen[eid]
            else:
                d["first_seen"] = today.isoformat()
        out.append(d)
    return out


def build(payload, prev):
    events = payload["events"]
    calendar = payload.get("calendar") or []
    # 日历也算进 version：只改日历（比如补了一场大厂大会）时 App 也必须重新拉一次
    version = hashlib.sha256(canon({
        "events": stable_events(events),
        "calendar": calendar,
    })).hexdigest()[:12]

    prev_events = (prev or {}).get("events") or []
    prev_ids = set(e.get("id") for e in prev_events)
    cur_ids = set(e.get("id") for e in events)
    new_ids = [e["id"] for e in events if e["id"] not in prev_ids] if prev else []
    removed = len(prev_ids - cur_ids) if prev else 0

    latest = {
        "updated": payload.get("updated") or stamp(),
        "city": payload.get("city", "上海"),
        "count": len(events),
        "version": version,
        "generated_at": stamp(),
        "new_count": len(new_ids),
        "new_ids": new_ids[:100],
        "new_tag_days": NEW_TAG_DAYS,
        "removed_count": removed,
        "sources": source_counts(events),
        # 上一版闸门的判断依据：各源原始抓取条数（fetch.py 产出，随 latest 带到下一版对比）
        "raw_sources": payload.get("raw_sources") or {},
        "calendar_count": len(calendar),
        "calendar": calendar,
        # 注入 first_seen 放在 version 算完之后：不参与哈希，否则每天都会变
        "events": mark_first_seen(events, prev),
    }
    raw = canon(latest)
    manifest = {
        "version": version,
        "count": len(events),
        "calendar_count": len(calendar),
        "new_count": len(new_ids),
        "updated": latest["updated"],
        "generated_at": latest["generated_at"],
        "latest_bytes": len(raw),
        "latest_sha256": hashlib.sha256(raw).hexdigest(),
        "endpoints": ENDPOINTS,
    }
    return latest, manifest


def upload_r2(files):
    """files: [(本地路径, 对象键, Cache-Control)]；未配置时静默跳过。"""
    keys = ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET")
    cfg = {k: os.environ.get(k) for k in keys}
    if not all(cfg.values()):
        return "跳过（未配置 R2 环境变量）"
    try:
        import boto3
        from botocore.config import Config
    except ImportError:
        return "跳过（boto3 未安装）"

    s3 = boto3.client(
        "s3",
        endpoint_url="https://%s.r2.cloudflarestorage.com" % cfg["R2_ACCOUNT_ID"],
        aws_access_key_id=cfg["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=cfg["R2_SECRET_ACCESS_KEY"],
        config=Config(signature_version="s3v4"),
        region_name="auto",
    )
    for local, key, cache in files:
        s3.upload_file(
            local, cfg["R2_BUCKET"], key,
            ExtraArgs={"ContentType": "application/json; charset=utf-8",
                       "CacheControl": cache},
        )
    return "已上传 %d 个对象到 R2/%s" % (len(files), cfg["R2_BUCKET"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default=os.path.join(ROOT, "data", "events_active.json"))
    ap.add_argument("--public", default=os.path.join(ROOT, "public"))
    ap.add_argument("--snapshots", default=os.path.join(ROOT, "data", "snapshots"))
    ap.add_argument("--min-ratio", type=float, default=0.70)
    ap.add_argument("--min-count", type=int, default=30)
    ap.add_argument("--max-age", type=float, default=3.0,
                    help="数据时间戳最长允许滞后多少小时（默认 3，CI 抓取后应为 0）")
    ap.add_argument("--force", action="store_true", help="跳过质量闸门（仅人工排障用）")
    ap.add_argument("--no-probe", action="store_true", help="跳过报名链接存活探测（离线时用）")
    ap.add_argument("--no-upload", action="store_true")
    args = ap.parse_args()

    prev_path = os.path.join(args.public, "latest.json")
    health_path = os.path.join(args.public, "health.json")
    prev = load(prev_path) if os.path.exists(prev_path) else None
    payload = load(args.input)
    added_dev, dropped_dev = merge_dev(payload)
    events = payload.get("events") or []
    if added_dev or dropped_dev:
        print("[DEV] 开发者大会：并入 %d 场，剔除已结束 %d 场"
              % (added_dev, len(dropped_dev)))
    events, expired = drop_expired(events)
    payload["events"] = events
    payload["count"] = len(events)
    if expired:
        print("[GATE] 已结束场次剔除：%d 场" % len(expired))
    cal_n = len(payload.get("calendar") or [])
    if cal_n:
        print("[DEV] 年度大会日历：%d 场（只有月份，无确切日期，不进列表）" % cal_n)

    wx_fixed = sanitize_wechat(events)
    if wx_fixed:
        print("[DEV] 公众号名称清洗：%d 处（「官方公告二维码」这类描述不当账号名）" % wx_fixed)

    if not args.no_probe:
        st = probe_links(events)
        if st["dead"]:
            print("[DEV] 链接探测：正常 %d，失效 %d，无法判断 %d"
                  % (st["ok"], st["dead"], st["unknown"]))

    problems = [] if args.force else validate(
        payload, prev, args.min_ratio, args.min_count, args.max_age)
    if problems:
        dump(health_path, {
            "ok": False, "checked_at": stamp(),
            "prev_version": (prev or {}).get("version", ""),
            "prev_count": (prev or {}).get("count", 0),
            "attempt_count": len(events), "problems": problems,
        }, pretty=True)
        print("[BLOCK] 质量闸门未通过，保留上一版：")
        for p in problems:
            print("   -", p)
        return 1

    latest, manifest = build(payload, prev)
    latest_path = os.path.join(args.public, "latest.json")
    manifest_path = os.path.join(args.public, "manifest.json")
    dump(latest_path, latest)
    dump(manifest_path, manifest, pretty=True)

    snap = os.path.join(args.snapshots, today_str() + ".json")
    dump(snap, payload)

    note = "跳过（--no-upload）" if args.no_upload else upload_r2([
        (manifest_path, "manifest.json", "public, max-age=60"),
        (latest_path, "latest.json", "public, max-age=300"),
        (snap, "snapshots/%s.json" % today_str(), "public, max-age=86400"),
    ])

    dump(health_path, {
        "ok": True, "checked_at": stamp(),
        "version": latest["version"], "count": latest["count"],
        "calendar_count": latest["calendar_count"],
        "new_count": latest["new_count"], "removed_count": latest["removed_count"],
        "expired_dropped": len(expired),
        "sources": latest["sources"], "publish": note,
    }, pretty=True)

    changed = (not prev) or prev.get("version") != latest["version"]
    print("[OK] version=%s count=%d 新增=%d 移除=%d 变化=%s"
          % (latest["version"], latest["count"], latest["new_count"],
             latest["removed_count"], "是" if changed else "否"))
    _t = datetime.now(CST).date()
    _tagged = 0
    for _e in latest["events"]:
        _fs = _e.get("first_seen")
        if _fs:
            try:
                _age = (_t - datetime.strptime(_fs, "%Y-%m-%d").date()).days
            except ValueError:
                _age = 999
            if 0 <= _age < NEW_TAG_DAYS:
                _tagged += 1
    print("     「新」标记 %d 场（窗口 %d 天）" % (_tagged, NEW_TAG_DAYS))
    print("     manifest %d B / latest %d B" %
          (os.path.getsize(manifest_path), os.path.getsize(latest_path)))
    print("     " + note)
    return 0


if __name__ == "__main__":
    sys.exit(main())
