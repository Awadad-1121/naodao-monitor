#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
脑岛（naodao.com）项目监控脚本
====================================================================
两个功能，共用一个轮询：

1) 新项目提醒：抓取首页「答题赚钱」列表（非加密项目，encryptionType=0），
   对比本地状态文件，发现新上线的项目就用邮箱推送项目信息。

2) 名额释放提醒：把你指定的「已满」项目加入监控（watch 列表），
   当剩余名额（总名额 - 已占用）变大——有人放弃/超时释放/研究者追加名额——
   同样发邮件提醒，方便你去捡漏。

数据来源（公开接口，无需登录、无 Cookie）：
    POST https://www.naodao.com/api/subjects-server/itemReleaseRecord/getMackMoneyList
    body: {"key":"","pageIndex":1,"pageSize":100,"hideLoad":false,
           "publishDateOrderBy":true,"priceOrderBy":"","placesOrderBy":true,
           "expectedTimeOrderBy":"","priceExclude":true,"encryptShow":false,"isMobile":0}

字段说明（实测）：
    total   = 名额上限        places = 已占用名额
    remaining = total - places（与首页卡片「名额 151/160」的分子一致）
    fee     = 报酬（元）      duration = 预计时长（分钟）
    equipment = 2 表示仅限电脑端作答，0 表示手机也能做
    encryptionType = 0 表示非加密项目

常用命令：
    python3 naodao_monitor.py init                  # 首次运行：只建基线，不推送
    python3 naodao_monitor.py                       # 检查一次（crontab / 计划任务用）
    python3 naodao_monitor.py loop                  # 常驻，按 config.interval 轮询
    python3 naodao_monitor.py test                  # 发一封测试邮件，验证邮箱配置
    python3 naodao_monitor.py watch add 1188562370423951362
    python3 naodao_monitor.py watch add https://www.naodao.com/project/1188562370423951362
    python3 naodao_monitor.py watch full            # 把当前所有已满项目一次性加入监控
    python3 naodao_monitor.py watch list            # 看正在监控哪些项目、各自剩余名额
    python3 naodao_monitor.py watch remove 1188562370423951362
    python3 naodao_monitor.py status                # 状态摘要
    python3 naodao_monitor.py check --dry-run       # 只看结果，不写状态、不发邮件

只依赖 Python 3 标准库。
"""

import argparse
import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone, timedelta
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

API_URL = "https://www.naodao.com/api/subjects-server/itemReleaseRecord/getMackMoneyList"
PROJECT_URL = "https://www.naodao.com/project/%s"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(BASE_DIR, "config.json")
DEFAULT_STATE = os.path.join(BASE_DIR, "state.json")
BJ_TZ = timezone(timedelta(hours=8))
DEFAULT_LOG = os.path.join(BASE_DIR, "naodao_monitor.log")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

DEFAULT_CONFIG_DATA = {
    "new_interval": 300,      # 新问卷检测周期（秒）
    "quota_interval": 120,    # 名额检测周期（秒）
    "fetch": {"page_size": 100, "timeout": 25, "retries": 3},
    "filters": {
        "enabled": True,
        "min_fee": 0,
        "max_duration": 0,
        "only_pc_allowed": False,
        "need_remaining": True,
        "include_keywords": [],
        "exclude_keywords": [],
    },
    "quota": {
        "enabled": True,
        "min_release": 1,
        "offline_after": 2,
        "notify_offline": False,
        "auto_watch": {          # 高价项目满员后自动纳入名额监控
            "enabled": True,
            "min_fee": 5,
            "max_age_days": 3,
        },
    },
    "notify": {
        "notify_on_baseline": False,
        "email": {
            "enabled": True,
            "smtp_host": "smtp.qq.com",
            "smtp_port": 465,
            "use_ssl": True,
            "user": "",
            "password": "",
            "to": [],
        },
    },
    "watch": [],
}


# ------------------------------------------------------------------ 基础工具
def log(msg, log_file=DEFAULT_LOG, echo=True):
    line = "[%s] %s" % (now_str(), msg)
    if echo:
        print(line, flush=True)
    if log_file:
        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


def load_json(path, default=None):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def deep_merge(base, extra):
    """把 extra 里的键合并进 base（用于补齐旧配置文件缺失的默认项）。"""
    out = dict(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        elif k not in out:
            out[k] = v
    return out


def strip_html(s):
    if not s:
        return ""
    s = re.sub(r"<[^>]+>", " ", str(s))
    s = html.unescape(s).replace("\xa0", " ")
    return re.sub(r"\s+", " ", s).strip()


def now_str():
    """统一用北京时间（GitHub runner 默认 UTC，直接 now() 会让邮件时间差 8 小时）。"""
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def mask_email(addr):
    """日志里只留脱敏后的邮箱，公开仓库的 Actions 日志不会暴露完整地址。"""
    addr = (addr or "").strip()
    if "@" not in addr:
        return "***" if addr else "-"
    name, domain = addr.split("@", 1)
    if len(name) <= 2:
        head = name[:1] + "***"
    else:
        head = name[:2] + "***" + (name[-1] if len(name) > 5 else "")
    return "%s@%s" % (head, domain)


def fmt_fee(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "-"
    return ("%.2f" % f).rstrip("0").rstrip(".")


# ------------------------------------------------------------------ 抓取
def fetch_items(cfg, size_override=None, price_exclude=None):
    """返回 (items列表, 元信息)。异常时抛 RuntimeError。

    price_exclude=True  → 只返回还有名额的项目（places 准确）
    price_exclude=False → 返回全部项目（含已满，但这类 places 会被置 0）
    """
    fetch = cfg["fetch"]
    size = int(size_override or fetch.get("page_size") or 100)
    timeout = int(fetch.get("timeout") or 25)
    retries = max(1, int(fetch.get("retries") or 3))
    payload = {
        "key": "",
        "pageIndex": 1,
        "pageSize": size,
        "hideLoad": False,
        "publishDateOrderBy": True,
        "priceOrderBy": "",
        "placesOrderBy": True,
        "expectedTimeOrderBy": "",
        "priceExclude": bool(fetch.get("price_exclude", True) if price_exclude is None else price_exclude),
        "encryptShow": False,      # 只看非加密项目
        "isMobile": int(fetch.get("is_mobile", 0)),   # 0=电脑端视图（手机端会把满员项目隐藏掉）
    }
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json;charset=UTF-8",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": UA,
        "Referer": "https://www.naodao.com/",
        "Origin": "https://www.naodao.com",
    }
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(API_URL, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
            data = json.loads(raw)
            if str(data.get("code")) != "200":
                raise RuntimeError("接口返回异常：%s %s" % (data.get("code"), data.get("msg") or data.get("desc")))
            items = [normalize(r) for r in (data.get("data") or [])]
            page = data.get("page") or {}
            return items, {"totalCount": page.get("totalCount"), "fetched": len(items)}
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt < retries:
                time.sleep(2 * attempt)
    raise RuntimeError("抓取失败（已重试 %d 次）：%s" % (retries, last_err))


def normalize(r):
    # 报酬有两种形式：固定 fee，或浮动区间 floatingRangeFee（如 "4-10"，此时 fee 为 0）
    fee = float(r.get("fee") or 0)
    fee_lo = fee_hi = fee
    fr = str(r.get("floatingRangeFee") or "").strip()
    if fr:
        nums = []
        for part in fr.replace("~", "-").replace("－", "-").replace("—", "-").split("-"):
            part = part.strip().lstrip("¥￥$")
            if part:
                try:
                    nums.append(float(part))
                except ValueError:
                    pass
        if nums:
            fee_lo, fee_hi = min(nums), max(nums)
            if fee <= 0:
                fee = fee_hi          # 浮动报酬按上限参与门槛判断
    total = int(r.get("total") or 0)
    # 平台字段 places = **剩余名额**（首页卡片分子 = total - places），不是已占人数
    avail = int(r.get("places") or 0)
    if total > 0:
        avail = max(0, min(avail, total))
    places = max(0, total - avail) if total else 0      # 换算成“已报人数”
    item_id = str(r.get("itemId") or r.get("id") or "")
    title = (r.get("itemReleaseTitle") or r.get("itemName") or "").strip()
    return {
        "item_id": item_id,
        "title": title,
        "fee": fee,
        "fee_lo": fee_lo,
        "fee_hi": fee_hi,
        "fee_text": ("%s–%s" % (fmt_fee(fee_lo), fmt_fee(fee_hi))) if fee_hi > fee_lo else fmt_fee(fee_hi),
        "duration": int(r.get("duration") or 0),
        "total": total,
        "places": places,                      # 已报人数
        "remaining": avail,                    # 剩余名额（平台 places 原值）
        "equipment": int(r.get("equipment") or 0),
        "encryption": int(r.get("encryptionType") or 0),
        "department": (r.get("department") or "").strip(),
        "release_date": (r.get("releaseDate") or r.get("createDate") or "").strip(),
        "text": (title + " " + strip_html(r.get("remark")) + " " + str(r.get("itemName") or "")).lower(),
        "head": (title + " " + strip_html(r.get("remark"))[:400]).lower(),
        "url": (r.get("shareLinks") or PROJECT_URL % item_id).strip(),
    }


# ------------------------------------------------------------------ 过滤
def pass_filter(item, filters):
    if not filters.get("enabled", True):
        return True, ""
    if float(item["fee"]) < float(filters.get("min_fee") or 0):
        return False, "报酬低于 %s 元" % fmt_fee(filters.get("min_fee"))
    max_dur = int(filters.get("max_duration") or 0)
    if max_dur and item["duration"] > max_dur:
        return False, "时长超过 %d 分钟" % max_dur
    if filters.get("only_pc_allowed") and item["equipment"] == 2:
        return False, "仅限电脑端"
    if filters.get("need_remaining", True) and item["remaining"] <= 0:
        return False, "名额已满"
    inc = [k for k in (filters.get("include_keywords") or []) if k]
    if inc and not any(k.lower() in item["text"] for k in inc):
        return False, "未命中关注关键词"
    for k in (filters.get("exclude_keywords") or []):
        if k and k.lower() in item["text"]:
            return False, "命中排除关键词「%s」" % k
    return True, ""


# ------------------------------------------------------------------ 邮件
def send_email(cfg, subject, html_body, plain_text, log_fn=log):
    em = (cfg.get("notify") or {}).get("email") or {}
    if not em.get("enabled", True):
        log_fn("邮件通知未启用，跳过发送")
        return False
    host = (em.get("smtp_host") or "").strip()
    user = (em.get("user") or "").strip()
    pwd = (em.get("password") or "").strip()
    to = [x.strip() for x in (em.get("to") or []) if x and x.strip()]
    if not host or not user or not pwd or not to:
        log_fn("邮件配置不完整（smtp_host / user / password / to），请检查 config.json")
        return False
    port = int(em.get("smtp_port") or 465)
    msg = MIMEText(html_body if html_body else plain_text, "html" if html_body else "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = formataddr((str(Header("脑岛监控", "utf-8")), user))
    msg["To"] = ", ".join(to)
    ctx = ssl.create_default_context()
    last_err = None
    for attempt in range(1, 4):
        try:
            if em.get("use_ssl", True):
                with smtplib.SMTP_SSL(host, port, timeout=25, context=ctx) as s:
                    s.login(user, pwd)
                    s.sendmail(user, to, msg.as_string())
            else:
                with smtplib.SMTP(host, port, timeout=25) as s:
                    s.starttls(context=ctx)
                    s.login(user, pwd)
                    s.sendmail(user, to, msg.as_string())
            log_fn("邮件已发送：%s -> %s" % (subject, ", ".join(mask_email(x) for x in to)))
            return True
        except Exception as e:  # noqa: BLE001
            last_err = e
            if attempt < 3:
                time.sleep(3 * attempt)
    err = str(last_err)
    for addr in [user] + to:
        if addr:
            err = err.replace(addr, mask_email(addr))
    log_fn("邮件发送失败（已重试 3 次）：%s" % err)
    return False


# ------------------------------------------------------------------ 邮件内容
# (标签, 正则, 作用范围)  scope: "all"=标题+说明开头, "title"=只看标题
ELIGIBILITY_RULES = [
    ("仅限男性", [r"仅限男", r"限男", r"只(?:招|要|限)男", r"男生优先"], "all"),
    ("仅限女性", [r"仅限女", r"限女", r"只(?:招|要|限)女", r"女生优先"], "all"),
    ("限在读学生", [r"在读学生", r"在校大学生", r"本硕(?:学生)?", r"在校生"], "all"),
    ("限大学生", [r"大学生", r"本科生"], "title"),
    ("限研究生", [r"(?:仅|只|限)[^。；]{0,6}研究生"], "all"),
    ("限初中生", [r"(?:仅|只|限)[^。；]{0,6}初中生"], "all"),
    ("限高中生", [r"(?:仅|只|限)[^。；]{0,6}高中生"], "all"),
    ("需电脑端", [r"电脑端", r"电脑作答", r"实体键盘", r"pc端"], "all"),
    ("需实名", [r"实名"], "all"),
    ("需未参加过前批", [r"未参加过", r"没做过", r"首次参与"], "all"),
]


def eligibility_tags(item):
    """从标题+说明开头抽几个「能否参与」的标签，抽不到就返回空。"""
    title = (item.get("title") or "").lower()
    head = item.get("head") or item.get("text", "")
    tags = []
    for tag, pats, scope in ELIGIBILITY_RULES:
        hay = title if scope == "title" else head
        if tag in tags:
            continue
        if any(re.search(p, hay) for p in pats):
            if tag == "仅限女性" and "仅限男性" in tags:
                continue                       # 男女都写了就不提示冲突
            tags.append(tag)
    if "限大学生" in tags and "限在读学生" in tags:
        tags.remove("限大学生")            # 同一件事只留更准确的
    order = {t: i for i, (t, _, _) in enumerate(ELIGIBILITY_RULES)}
    tags.sort(key=lambda t: order.get(t, 99))
    return tags[:4]


def quota_line(item):
    return "剩余 %d / 共 %d" % (item["remaining"], item["total"])


def _wrap(sub, meta, cards):
    """统一的邮件外壳：单列卡片式，手机上不塌。"""
    return """<div style="background:#f5f6f8;padding:0;margin:0">
<div style="max-width:640px;margin:0 auto;background:#ffffff;padding:18px 14px 24px;
font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif">
<div style="font-size:17px;font-weight:600;color:#1a1a1a;line-height:1.4">%s</div>
<div style="font-size:12px;color:#9aa0a6;margin-top:6px">%s</div>
<div style="height:14px"></div>
%s
</div></div>""" % (sub, meta, cards)


def _card(title, url, meta, sub=""):
    sub_html = ('<div style="font-size:12px;color:#8a8f98;margin-top:6px;line-height:1.6">%s</div>' % sub) if sub else ""
    return ("""<div style="border:1px solid #e9ecf1;border-radius:10px;padding:12px 14px;margin-bottom:10px">
<a href="%s" style="color:#1668dc;text-decoration:none;font-size:15px;font-weight:600;line-height:1.45">%s</a>
<div style="font-size:13px;color:#3c4043;margin-top:8px;line-height:1.5">%s</div>
%s
<div style="font-size:12px;margin-top:8px"><a href="%s" style="color:#1668dc;text-decoration:none">打开项目 →</a></div>
</div>""" % (html.escape(url), html.escape(title), meta, sub_html, html.escape(url)))


def age_days(ts):
    """给定时间串距今多少天；解析失败返回 0。"""
    try:
        t = datetime.strptime((ts or "")[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ_TZ)
    except ValueError:
        return 0.0
    return max(0.0, (datetime.now(BJ_TZ) - t).total_seconds() / 86400)


def stale_hours(release_date):
    """项目首次出现时，距它自填的上线时间已过多少小时（平台可能延迟公开）。"""
    try:
        rel = datetime.strptime((release_date or "")[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ_TZ)
    except ValueError:
        return 0.0
    return max(0.0, (datetime.now(BJ_TZ) - rel).total_seconds() / 3600)


def build_new_email(items):
    cards = []
    for it in items:
        if it["remaining"] <= 0:
            quota_txt = "已满 %d/%d" % (it["total"], it["total"])
        else:
            quota_txt = "已报 %d/%d" % (it["places"], it["total"])
        meta = "¥%s　·　%d 分钟　·　%s" % (it.get("fee_text") or fmt_fee(it["fee"]), it["duration"], quota_txt)
        tags = eligibility_tags(it)
        rel = (it.get("release_date") or "")[5:16]
        lag = stale_hours(it.get("release_date"))
        line = ([it["department"]] if it["department"] else []) + tags
        if lag >= 1:
            line.append("滞后 %.1f 小时才公开" % lag)
        if rel:
            line.append("上线 %s" % rel)
        sub = html.escape("　·　".join(line))
        cards.append(_card(it["title"], it["url"], meta, sub))
    body = _wrap("脑岛新上线项目 %d 个" % len(items),
                 "检查时间 %s（北京时间）" % now_str()[5:16], "".join(cards))
    plain = "脑岛新上线项目 %d 个（%s）\n" % (len(items), now_str())
    for it in items:
        plain += "- %s ｜¥%s ｜%d分钟 ｜已报 %d/%d\n  %s\n" % (
            it["title"], it.get("fee_text") or fmt_fee(it["fee"]), it["duration"], it["places"], it["total"], it["url"])
    return "[脑岛] 新问卷 %d 个（%s）" % (len(items), now_str()[5:10]), body, plain


def build_quota_email(alerts):
    cards = []
    for it, old in alerts:
        delta = it["remaining"] - old
        meta = "释放 %d 个　·　已报 %d/%d　·　¥%s / %d 分钟" % (
            delta, it["total"] - it["remaining"], it["total"], it.get("fee_text") or fmt_fee(it["fee"]), it["duration"])
        cards.append(_card(it["title"], it["url"], meta))
    body = _wrap("名额释放：%d 个项目" % len(alerts),
                 "检查时间 %s（北京时间）　手快有手慢无" % now_str()[5:16], "".join(cards))
    plain = "名额释放（%s）\n" % now_str()
    for it, old in alerts:
        plain += "- %s ｜释放 %d 个，剩 %d/%d ｜ %s\n" % (
            it["title"], it["remaining"] - old, it["remaining"], it["total"], it["url"])
    return "[脑岛] 名额释放 %d 个项目" % len(alerts), body, plain


def build_offline_email(offline):
    rows = []
    for x in offline:
        rows.append(
            "<tr><td style='padding:8px 10px;border-bottom:1px solid #eee'>"
            "<a href='%s' style='color:#1a73e8;text-decoration:none'>%s</a></td>"
            "<td style='padding:8px 10px;border-bottom:1px solid #eee;color:#888;white-space:nowrap'>"
            "已停止监控</td></tr>" % (html.escape(x["url"]), html.escape(x["title"]))
        )
    body = """<div style="font-family:-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;font-size:14px;color:#222">
<h3 style="margin:0 0 4px">%d 个问卷已下线，已停止监控</h3>
<div style="color:#888;font-size:12px;margin-bottom:12px">连续多轮在列表里找不到，判定为已结束/被下架，已自动从监控名单移除</div>
<table style="border-collapse:collapse;width:100%%"><tbody>%s</tbody></table>
</div>""" % (len(offline), "".join(rows))
    plain = "以下问卷已下线，已停止监控（%s）：\n" % now_str()
    for x in offline:
        plain += "- %s ｜ %s\n" % (x["title"], x["url"])
    return "[脑岛] %d 个问卷已下线，停止监控" % len(offline), body, plain


# ------------------------------------------------------------------ 主流程
def apply_env_overrides(cfg):
    """允许用环境变量覆盖敏感项，方便放 GitHub Secrets。"""
    em = (cfg.get("notify") or {}).setdefault("email", {})
    if os.environ.get("NAODAO_MAIL_USER"):
        em["user"] = os.environ["NAODAO_MAIL_USER"].strip()
    if os.environ.get("NAODAO_MAIL_PASSWORD"):
        em["password"] = os.environ["NAODAO_MAIL_PASSWORD"].strip()
    if os.environ.get("NAODAO_MAIL_TO"):
        em["to"] = [x.strip() for x in os.environ["NAODAO_MAIL_TO"].replace(";", ",").split(",") if x.strip()]
    if os.environ.get("NAODAO_SMTP_HOST"):
        em["smtp_host"] = os.environ["NAODAO_SMTP_HOST"].strip()
    for env_key, cfg_key in (("NAODAO_NEW_INTERVAL", "new_interval"),
                             ("NAODAO_QUOTA_INTERVAL", "quota_interval")):
        v = os.environ.get(env_key)
        if v and str(v).isdigit():
            cfg[cfg_key] = int(v)
    return cfg


def load_cfg(path):
    raw = load_json(path, None)
    if raw is None:
        cfg = json.loads(json.dumps(DEFAULT_CONFIG_DATA))
        save_json(path, cfg)
        log("未找到配置文件，已生成默认配置：%s（请填邮箱授权码）" % path)
        return apply_env_overrides(cfg)
    merged = deep_merge(raw, DEFAULT_CONFIG_DATA)
    merged["watch"] = [str(x) for x in (raw.get("watch") or [])]
    return apply_env_overrides(merged)


def load_state(path):
    st = load_json(path, None) or {}
    st.setdefault("version", 1)
    st.setdefault("known", {})
    st.setdefault("quota", {})
    st.setdefault("paused", {})
    st.setdefault("last_check", "")
    st.setdefault("checks", 0)
    return st


def summary_line(res):
    """每轮只报「有没有事发生」，不报在架总数。"""
    new_n, quota_n = len(res["new"]), len(res["quota"])
    if not new_n and not quota_n and not res.get("offline"):
        mode = res.get("mode")
        if mode == "quota":
            return "本轮名额无变化"
        if mode == "new":
            return "本轮无新问卷"
        return "本轮无变化（无新问卷、无名额释放）"
    parts = []
    if new_n:
        parts.append("新问卷 %d 条" % new_n)
    if quota_n:
        parts.append("名额释放 %d 个" % quota_n)
    if res.get("offline"):
        parts.append("下线停止监控 %d 个" % len(res["offline"]))
    if res["sent"]:
        tail = "，邮件已发送"
    elif res.get("dry_run"):
        tail = "，dry-run 未发信"
    else:
        tail = ""
    return "本轮：" + "，".join(parts) + tail


def do_check(cfg, state, dry_run=False, force_baseline=False, quiet=False, verbose=False,
             do_new=True, do_quota=True):
    logf = (lambda m: None) if quiet else log
    items_open, meta = fetch_items(cfg, price_exclude=True)          # 还有名额的，places 可信
    items_all, _ = fetch_items(cfg, price_exclude=False)             # 全部，含已满
    open_ids = {it["item_id"] for it in items_open}
    by_id = {it["item_id"]: it for it in items_open}
    # ---- 判满需要“连续缺席有余额列表”确认，防新项目刚上线时两列表不同步导致误判
    fs = state.setdefault("full_streak", {})
    for iid in list(fs):
        if iid in open_ids:
            fs.pop(iid, None)          # 出现在有余额列表 → 连续计数归零
    for it in items_all:
        if it["item_id"] not in open_ids:
            fs[it["item_id"]] = int(fs.get(it["item_id"], 0)) + 1
    FULL_CONFIRM_ROUNDS = 2
    # 曾在“有余额列表”出现过的项目，一旦缺席即可立刻判满（零延迟）；
    # 从没出现过的新项目才需连续两轮确认，避免列表滞后误判。
    was_open = state.setdefault("was_open", {})
    for iid in list(was_open):
        if iid in open_ids:
            was_open[iid] = now_str()
        elif iid not in state["known"]:
            was_open.pop(iid, None)
    for iid in open_ids:
        was_open.setdefault(iid, now_str())

    def confirmed_full(it):
        iid = it["item_id"]
        if iid in open_ids:
            return False
        if iid in was_open:                 # 以前开放过 → 现在掉出列表 = 真满，无需等
            return True
        return int(fs.get(iid, 0)) >= FULL_CONFIRM_ROUNDS

    items = list(items_open)
    for it in items_all:
        if it["item_id"] in open_ids:
            continue
        # 不在“有余额列表”里时，以接口剩余名额(places)为准判定，不再一律当已满。
        # 新项目上线常先出现在全量列表、几分钟后才进有余额列表，那期间剩余仍是满额，不能判满。
        if it["remaining"] > 0:
            it["full"] = False
            logf("暂未进有余额列表但剩余 %d/%d，按未满处理：%s"
                 % (it["remaining"], it["total"], it["title"][:24]))
        else:
            it["full"] = True
        items.append(it)
        by_id[it["item_id"]] = it
    # 升级兼容：首次合并时把已满项目静默记入已知，避免一次性刷出十几条“新问卷”
    if not state.get("all_synced"):
        for it in items_all:
            known_pre = state["known"].setdefault(it["item_id"], {})
            if not known_pre:
                known_pre.update({"title": it["title"], "first_seen": now_str(), "last_seen": now_str()})
        state["all_synced"] = True
        logf("首次同步“含已满”全量列表：静默登记 %d 个项目" % len(items_all))
    known = state["known"]
    baseline = force_baseline or not known

    new_items, filtered = [], []
    for it in items:
        if not do_new:
            break
        if it["item_id"] in known:
            continue
        if it["encryption"] != 0:          # 非加密项目之外的直接跳过
            continue
        ok, why = pass_filter(it, cfg["filters"])
        if ok:
            new_items.append(it)
        else:
            filtered.append((it, why))

    if verbose:
        logf("抓取完成：新增 %d 个，过滤掉 %d 个" % (len(new_items), len(filtered)))

    # ---- 高价满员项目主动纳入名额监控
    aw = state.setdefault("auto_watch", {})
    aw_cfg = cfg["quota"].get("auto_watch") or {}
    if do_quota and aw_cfg.get("enabled", True):
        min_fee = float(aw_cfg.get("min_fee") or 5)
        manual = set(str(x) for x in cfg["watch"])
        for it in items:
            wid = it["item_id"]
            if wid in manual or wid in aw:
                continue
            blocked = state.get("blocked_auto") or {}
            # 用户手动踢出的项目不再自动纳入：按 id，也按标题（同类新批次一并排除）
            blocked_titles = {v.get("title") for v in blocked.values() if isinstance(v, dict)}
            if wid in blocked or it["title"] in blocked_titles:
                continue
            if it["encryption"] != 0 or float(it["fee"] or 0) < min_fee or it["remaining"] > 0:
                continue
            if not it.get("full"):          # 只纳真满的项目，排除刚上线还没进有余额列表的
                continue
            if age_days(it.get("release_date")) > (aw_cfg.get("max_age_days") or 3):
                continue     # 上线太久的满员项目不再纳入
            aw[wid] = {"title": it["title"], "fee": it["fee"], "added_at": now_str(),
                       "release_date": it.get("release_date") or ""}
            logf("自动加入名额监控（¥%s 已满 %d/%d）：%s" % (
                it.get("fee_text") or fmt_fee(it["fee"]), it["total"] - it["remaining"], it["total"], it["title"][:28]))
    # 过期清理：纳入后长期没有名额释放就摘掉，避免名单无限膨胀
    max_age = float(aw_cfg.get("max_age_days") or 3)
    for wid in list(aw):
        rel = aw[wid].get("release_date") or (by_id.get(wid) or {}).get("release_date") or ""
        days = age_days(rel) if rel else (age_days(aw[wid].get("added_at")) if aw[wid].get("added_at") else 0)
        if days > max_age:
            title = aw[wid].get("title") or wid
            aw.pop(wid, None)
            state["quota"].pop(wid, None)
            logf("上线已超过 %d 天，移出自动监控：%s" % (max_age, title))

    # ---- 名额释放 + 下线判定
    quota_alerts, offline = [], []
    paused = state["paused"]
    offline_after = max(1, int(cfg["quota"].get("offline_after") or 2))
    watch_all = list(cfg["watch"]) + [w for w in aw if w not in set(cfg["watch"])]
    for wid in (watch_all if do_quota else []):
        it = by_id.get(wid)
        prev = state["quota"].get(wid)
        if it is None:
            # 已满项目也会出现在 priceExclude=false 全量列表里，
            # 两个列表都彻底看不到 = 项目被平台下架/结束，不再等待
            prev_full = (prev or {}).get("remaining", 1) <= 0
            need = offline_after if not prev_full else max(offline_after, 3)
            miss = int((paused.get(wid) or {}).get("missing", 0)) + 1
            paused[wid] = {"missing": miss, "since": now_str()}
            if miss < need:
                logf("监控项目 %s 本轮没出现（%d/%d），下轮再确认" % (wid, miss, need))
                continue
            # 复核：放大页数、两个列表都查一遍，排除翻页/缓存造成的假下线
            try:
                full_items, _ = fetch_items(cfg, size_override=200, price_exclude=False)
                open_items, _ = fetch_items(cfg, size_override=200, price_exclude=True)
                still_there = any(x["item_id"] == wid for x in full_items + open_items)
            except Exception:  # noqa: BLE001
                still_there = True      # 复核失败就当还在，绝不误删
            if still_there:
                logf("监控项目 %s 复核仍在架，继续监控" % wid)
                continue
            title = (prev or {}).get("title") or wid
            offline.append({"item_id": wid, "title": title, "url": PROJECT_URL % wid})
            paused.pop(wid, None)
            state["quota"].pop(wid, None)
            state.setdefault("offline", {})[wid] = {"title": title, "detected_at": now_str()}
            logf("项目已下线，自动停止监控：%s（%s）" % (title, wid))
            continue
        paused.pop(wid, None)
        cur_rem = it["remaining"]
        if prev is None:
            state["quota"][wid] = {"title": it["title"], "total": it["total"],
                                   "places": it["places"], "remaining": cur_rem, "seen_at": now_str()}
            logf("监控项目建立基线：%s 剩 %d/%d" % (it["title"], cur_rem, it["total"]))
            continue
        delta = cur_rem - int(prev.get("remaining", cur_rem))
        if cfg["quota"].get("enabled", True) and delta >= int(cfg["quota"].get("min_release") or 1):
            quota_alerts.append((it, int(prev.get("remaining", 0))))
            logf("名额释放：%s 剩 %d/%d（+%d）" % (it["title"], cur_rem, it["total"], delta))
        state["quota"][wid] = {"title": it["title"], "total": it["total"],
                               "places": it["places"], "remaining": cur_rem, "seen_at": now_str()}

    # ---- 下线项目：从监控名单里摘掉（写回 config.json 由调用方负责）
    watch_changed = False
    if offline:
        drop = {x["item_id"] for x in offline}
        cfg["watch"] = [w for w in cfg["watch"] if w not in drop]
        for w in list(state.get("auto_watch") or {}):
            if w in drop:
                state["auto_watch"].pop(w, None)
        watch_changed = True

    # ---- 发信
    sent = []
    if dry_run:
        for it in new_items:
            print("  [新] %s ｜¥%s ｜%d分钟 ｜剩%d/%d ｜%s" % (
                it["title"], it.get("fee_text") or fmt_fee(it["fee"]), it["duration"], it["remaining"], it["total"], it["url"]))
        for it, old in quota_alerts:
            print("  [释放] %s ｜%d->%d ｜%s" % (it["title"], old, it["remaining"], it["url"]))
        for x in offline:
            print("  [下线] %s ｜已停止监控 ｜%s" % (x["title"], x["url"]))
        return {"new": new_items, "quota": quota_alerts, "sent": sent, "filtered": filtered,
                "offline": offline, "watch_changed": watch_changed, "dry_run": True}

    if baseline:
        logf("首次运行，建立基线（%d 个项目），不推送历史项目" % len(items))
        if cfg["notify"].get("notify_on_baseline"):
            subj, body, plain = build_new_email(items[:20])
            send_email(cfg, "[脑岛] 监控已启动，当前在架 %d 个项目" % len(items), body, plain, logf)
    else:
        if new_items:
            subj, body, plain = build_new_email(new_items)
            if send_email(cfg, subj, body, plain, logf):
                sent.append("new:%d" % len(new_items))
        if quota_alerts:
            subj, body, plain = build_quota_email(quota_alerts)
            if send_email(cfg, subj, body, plain, logf):
                sent.append("quota:%d" % len(quota_alerts))
        if offline and cfg["quota"].get("notify_offline", False):
            subj, body, plain = build_offline_email(offline)
            if send_email(cfg, subj, body, plain, logf):
                sent.append("offline:%d" % len(offline))

    # ---- 写状态
    stamp = now_str()
    if do_new:
        for it in items:
            e = known.setdefault(it["item_id"], {})
            e.update({"title": it["title"], "first_seen": e.get("first_seen") or stamp,
                      "last_seen": stamp})
    state["last_check"] = stamp
    state["checks"] = int(state.get("checks") or 0) + 1
    state["stats"] = {"fetched": len(items), "new": len(new_items), "quota": len(quota_alerts),
                      "sent": sent}
    return {"new": new_items, "quota": quota_alerts, "sent": sent, "filtered": filtered,
            "offline": offline, "watch_changed": watch_changed}


# ------------------------------------------------------------------ 命令行
def parse_id(s):
    s = str(s).strip()
    m = re.search(r"(\d{6,})", s)
    return m.group(1) if m else ""


def cmd_init(cfg, state, path, dry_run=False):
    items, _ = fetch_items(cfg)
    for it in items:
        state["known"][it["item_id"]] = {"title": it["title"], "first_seen": now_str(), "last_seen": now_str()}
    state["last_check"] = now_str()
    state["checks"] = int(state.get("checks") or 0) + 1
    if not dry_run:
        save_json(path, state)
    log("基线已建立：当前在架项目已记为已知，之后只通知新上线的")


def cmd_watch(cfg, state, path, args):
    action = (args[0] if args else "list").lower()
    watch = set(cfg["watch"])
    if action in ("add", "remove"):
        if len(args) < 2:
            print("用法：watch add|remove <项目ID或链接> [...]")
            return
        items, _ = fetch_items(cfg)
        by_id = {it["item_id"]: it for it in items}
        for raw in args[1:]:
            pid = parse_id(raw)
            if not pid:
                # 不是 ID/链接，当成标题关键词去匹配当前在架项目
                kw = raw.strip().lower()
                hits = [it for it in items if kw and kw in it["title"].lower()]
                if len(hits) == 1:
                    pid = hits[0]["item_id"]
                    print("按标题匹配到：%s" % hits[0]["title"])
                elif hits:
                    print("「%s」匹配到 %d 个项目，请改用 ID/链接指定其中一个：" % (raw, len(hits)))
                    for it in hits[:10]:
                        print("  - %s ｜%s ｜%s" % (it["title"], quota_line(it), it["item_id"]))
                    continue
                else:
                    print("跳过无法识别的输入：%s（当前在架项目里没有匹配的标题，请改用 ID/链接）" % raw)
                    continue
            if action == "add":
                watch.add(pid)
                it = by_id.get(pid)
                if it:
                    state["quota"][pid] = {"title": it["title"], "total": it["total"], "places": it["places"],
                                           "remaining": it["remaining"], "seen_at": now_str()}
                    print("已加入监控：%s（当前剩 %d/%d）" % (it["title"], it["remaining"], it["total"]))
                else:
                    print("已加入监控：%s（当前列表里没找到，可能已下架/加密，后续出现时会自动接管）" % pid)
            else:
                watch.discard(pid)
                state["quota"].pop(pid, None)
                state["paused"].pop(pid, None)
                print("已移除监控：%s" % pid)
        cfg["watch"] = sorted(watch)
        save_json(DEFAULT_CONFIG, cfg)
        save_json(path, state)
        return
    if action == "full":
        items, _ = fetch_items(cfg)
        full = [it for it in items if it["remaining"] <= 0]
        for it in full:
            watch.add(it["item_id"])
            state["quota"][it["item_id"]] = {"title": it["title"], "total": it["total"], "places": it["places"],
                                             "remaining": it["remaining"], "seen_at": now_str()}
        cfg["watch"] = sorted(watch)
        save_json(DEFAULT_CONFIG, cfg)
        save_json(path, state)
        print("已把 %d 个「名额已满」项目加入监控：" % len(full))
        for it in full:
            print("  - %s ｜%s ｜ %s" % (it["title"], quota_line(it), it["url"]))
        return
    # list
    items, _ = fetch_items(cfg)
    by_id = {it["item_id"]: it for it in items}
    if not cfg["watch"]:
        print("监控列表为空。用 `watch add <项目ID或链接>` 添加，或 `watch full` 批量加入已满项目。")
        return
    print("正在监控 %d 个项目：" % len(cfg["watch"]))
    for pid in cfg["watch"]:
        it = by_id.get(pid)
        if it:
            print("  - %s ｜%s ｜%s" % (it["title"], quota_line(it), PROJECT_URL % pid))
        else:
            print("  - %s ｜当前列表未找到（可能已下架） ｜%s" % (pid, PROJECT_URL % pid))


def cmd_status(cfg, state, path):
    print("配置：%s" % DEFAULT_CONFIG)
    print("状态：%s" % path)
    print("检测周期：新问卷每 %s 秒、名额每 %s 秒" % (
        cfg.get("new_interval") or 300, cfg.get("quota_interval") or 120))
    print("已知项目：%d 个" % len(state["known"]))
    print("监控项目：%d 个（已满的才有意义）" % len(cfg["watch"]))
    print("最近检查：%s，累计检查 %s 次" % (state.get("last_check") or "-", state.get("checks") or 0))
    st = state.get("stats") or {}
    if st:
        print("上次结果：抓取 %s 个，新增 %s 个，名额释放 %s 个" % (
            st.get("fetched"), st.get("new"), st.get("quota")))
    em = (cfg.get("notify") or {}).get("email") or {}
    print("邮件：%s%s" % (mask_email(em.get("user")) if em.get("user") else "未配置",
                          "→" + ",".join(mask_email(x) for x in (em.get("to") or [])) if em.get("to") else ""))


def main():
    global DEFAULT_CONFIG
    ap = argparse.ArgumentParser(description="脑岛（naodao.com）新项目 + 名额释放监控")
    ap.add_argument("command", nargs="?", default="check",
                    choices=["check", "init", "loop", "test", "watch", "status", "once"],
                    help="check/init/loop/test/watch/status")
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    ap.add_argument("--state", default=DEFAULT_STATE)
    ap.add_argument("--dry-run", action="store_true", help="不写状态、不发邮件，只打印结果")
    ap.add_argument("--quiet", action="store_true", help="只写日志文件，不打印")
    ap.add_argument("--verbose", action="store_true", help="额外打印抓取与过滤明细")
    ap.add_argument("--flag-out", default="", help="把本轮是否有事件写进这个文件（1/0），供 CI 判断")
    args, extra = ap.parse_known_args()

    DEFAULT_CONFIG = os.path.abspath(args.config)
    state_path = os.path.abspath(args.state)
    cfg = load_cfg(DEFAULT_CONFIG)
    state = load_state(state_path)

    if args.command == "init":
        cmd_init(cfg, state, state_path, args.dry_run)
        return 0

    if args.command == "test":
        items, meta = fetch_items(cfg)
        full = [it for it in items if it["remaining"] <= 0]
        subj = "[脑岛] 测试邮件：通知通道正常"
        body = ("<div style='font-family:-apple-system,\"PingFang SC\",sans-serif;font-size:14px'>"
                "<h3 style='margin:0 0 8px'>通知通道正常</h3>"
                "<p style='color:#555;margin:0 0 6px'>这条邮件只是确认邮箱配置可用。</p>"
                "<p style='color:#999'>之后只有两种情况才会再发信：① 有新的非加密项目上线；② 你监控的项目名额释放。</p></div>")
        plain = "通知通道正常。之后只有新问卷上线或名额释放时才会再发信。"
        ok = send_email(cfg, subj, body, plain)
        return 0 if ok else 1

    if args.command == "watch":
        cmd_watch(cfg, state, state_path, extra)
        return 0

    if args.command == "status":
        cmd_status(cfg, state, state_path)
        return 0

    if args.command == "loop":
        def iv_of(c, key, fallback):
            try:
                return max(30, int(c.get(key) or fallback))
            except (TypeError, ValueError):
                return fallback

        new_iv = iv_of(cfg, "new_interval", 300)
        quota_iv = iv_of(cfg, "quota_interval", 120)
        log("常驻模式启动：新问卷每 %d 秒、名额每 %d 秒（Ctrl+C 退出）；"
            "每轮重读 config.json，改名单/周期不用重启" % (new_iv, quota_iv))
        last_new = last_quota = 0.0
        while True:
            try:
                cfg = load_cfg(DEFAULT_CONFIG)      # 每轮重读，改名单/周期立即生效
                new_iv = iv_of(cfg, "new_interval", 300)
                quota_iv = iv_of(cfg, "quota_interval", 120)
                tick = max(30, min(new_iv, quota_iv))
                now = time.time()
                do_new = now - last_new >= new_iv
                do_quota = now - last_quota >= quota_iv
                if do_new or do_quota:
                    aw_before = (len(state.get("auto_watch") or {}), bool(state.get("all_synced")))
                    res = do_check(cfg, state, dry_run=args.dry_run, quiet=args.quiet,
                                   verbose=args.verbose, do_new=do_new, do_quota=do_quota)
                    res["mode"] = ("both" if do_new and do_quota else ("new" if do_new else "quota"))
                    if not args.dry_run:
                        save_json(state_path, state)
                        if res.get("watch_changed"):
                            save_json(DEFAULT_CONFIG, cfg)
                    if not args.dry_run and (len(state.get("auto_watch") or {}), bool(state.get("all_synced"))) != aw_before:
                        save_json(state_path, state)
                    log(summary_line(res))
                    if do_new:
                        last_new = now
                    if do_quota:
                        last_quota = now
            except Exception as e:  # noqa: BLE001
                log("本轮异常：%s" % e)
            time.sleep(max(30, min(new_iv, quota_iv)))

    # check / once
    aw_before = (len(state.get("auto_watch") or {}), bool(state.get("all_synced")))
    try:
        res = do_check(cfg, state, dry_run=args.dry_run, quiet=args.quiet,
                       verbose=args.verbose)
    except Exception as e:  # noqa: BLE001
        log("检查失败：%s" % e)
        return 2
    if not args.dry_run:
        save_json(state_path, state)
        if res.get("watch_changed"):
            save_json(DEFAULT_CONFIG, cfg)
    log(summary_line(res))
    if args.flag_out:
        aw_after = (len(state.get("auto_watch") or {}), bool(state.get("all_synced")))
        has = 1 if (res["new"] or res["quota"] or res.get("offline") or aw_after != aw_before) else 0
        try:
            with open(args.flag_out, "w", encoding="utf-8") as f:
                f.write(str(has))
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
