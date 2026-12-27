#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""QQ 邮箱定时清理：彻底删除「发件人名称或主题包含指定关键词」的邮件。

QQ 邮箱里两份监控通知邮件的发件人显示名分别是「脑岛监控」「问卷监控」，
所以按发件人名称匹配最准，主题也一并参与匹配。

环境变量：
  MAIL_USER       QQ 邮箱地址（复用监控仓库已有 secret）
  MAIL_PASSWORD   QQ 邮箱授权码（同上）
  CLEAN_KEYWORDS  主题关键词，逗号分隔，默认「脑岛监控,问卷监控」
  DRY_RUN         true 时只列出不删除
  SCOPE_DAYS      只看最近多少天的邮件，默认 60
  SCAN_LIMIT      每个文件夹最多扫描多少封最近的邮件，默认 1500
"""
import os
import re
import sys
import ssl
import imaplib
import email
from email.header import decode_header, make_header
from email.parser import HeaderParser
from datetime import datetime, timedelta, timezone

CST = timezone(timedelta(hours=8))

HOST = os.environ.get("QQ_IMAP_HOST", "imap.qq.com").strip()
PORT = int(os.environ.get("QQ_IMAP_PORT", "993"))
USER = os.environ.get("MAIL_USER", "").strip()
PASS = os.environ.get("MAIL_PASSWORD", "").strip()
RAW_KW = os.environ.get("CLEAN_KEYWORDS", "脑岛监控,问卷监控") or "脑岛监控,问卷监控"
KEYWORDS = [k.strip() for k in RAW_KW.replace("，", ",").replace(";", ",").split(",") if k.strip()]
DRY_RUN = os.environ.get("DRY_RUN", "false").strip().lower() in ("1", "true", "yes", "on")
SCOPE_DAYS = int(os.environ.get("SCOPE_DAYS", "60") or 60)
SCAN_LIMIT = int(os.environ.get("SCAN_LIMIT", "1500") or 1500)

TRASH_HINTS = ("已删除", "deleted", "trash", "trash messages", "已永久删除")


def log(msg):
    print(f"[{datetime.now(CST).strftime('%Y-%m-%d %H:%M:%S')} CST] {msg}", flush=True)


def decode_mime(value):
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def imap_utf7_decode(name):
    """IMAP 文件夹名（modified UTF-7）解码，失败则原样返回。"""
    try:
        import base64
        out, buf = [], []
        i = 0
        while i < len(name):
            ch = name[i]
            if ch == "&":
                j = name.find("-", i)
                if j == -1:
                    out.append(name[i:])
                    break
                chunk = name[i + 1:j]
                if chunk == "":
                    out.append("&")
                else:
                    raw = chunk.replace(",", "/")
                    raw += "=" * (-len(raw) % 4)
                    out.append(base64.b64decode(raw).decode("utf-16-be"))
                i = j + 1
            else:
                out.append(ch)
                i += 1
        return "".join(out)
    except Exception:
        return name


def list_folders(M):
    """返回 [(原始名, 解码名)]"""
    typ, data = M.list()
    folders = []
    if typ != "OK":
        return folders
    for item in data:
        try:
            line = item.decode("utf-8", "replace") if isinstance(item, bytes) else str(item)
            # 形如 (\HasNoChildren) "/" "INBOX"
            parts = line.split('"')
            if len(parts) >= 3:
                raw = parts[-2]
            else:
                raw = line.split()[-1].strip('"')
            folders.append((raw, imap_utf7_decode(raw)))
        except Exception:
            continue
    return folders


def pick_folders(M):
    """INBOX 优先，其后是各语言命名的「已删除」文件夹。"""
    folders = list_folders(M)
    picked = []
    by_raw = {raw: name for raw, name in folders}
    if "INBOX" in by_raw:
        picked.append("INBOX")
    else:
        picked.append("INBOX")
    for raw, name in folders:
        low = name.lower()
        if raw == "INBOX":
            continue
        if any(h in low for h in TRASH_HINTS):
            picked.append(raw)
    # 兜底：有的账号已删除文件夹叫别的名字但 list 里带 \Trash 标记，这里只在没找到时补
    if len(picked) == 1:
        for raw, name in folders:
            if "删除" in name or "rash" in name:
                picked.append(raw)
                break
    return picked, by_raw


def match_mail(subject, from_name):
    """关键词出现在「主题」或「发件人显示名」里就算命中。"""
    fields = [(subject or "").lower(), (from_name or "").lower()]
    for kw in KEYWORDS:
        k = kw.lower()
        for f in fields:
            if k and k in f:
                return kw
    return None


def process_folder(M, raw_folder, display_name):
    log(f"=== 处理文件夹: {display_name} ({raw_folder}) ===")
    try:
        typ, _ = M.select(f'"{raw_folder}"', readonly=False)
        if typ != "OK":
            log(f"  跳过：无法以读写方式打开该文件夹")
            return 0, 0
    except Exception as e:
        log(f"  跳过：打开失败 {e}")
        return 0, 0

    typ, data = M.uid("SEARCH", None, "ALL")
    if typ != "OK":
        log("  跳过：SEARCH 失败")
        return 0, 0
    uids = (data[0] or b"").split()
    total = len(uids)
    if not uids:
        log("  文件夹为空")
        return 0, 0

    uids = uids[-SCAN_LIMIT:]
    log(f"  文件夹共 {total} 封，扫描最近 {len(uids)} 封")

    since = (datetime.now(CST) - timedelta(days=SCOPE_DAYS)).strftime("%d-%b-%Y")
    matched = []
    batch = 100
    parser = HeaderParser()
    for i in range(0, len(uids), batch):
        chunk = uids[i:i + batch]
        uid_set = b",".join(chunk).decode()
        try:
            typ, resp = M.uid("FETCH", uid_set,
                              "(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM DATE)])")
        except Exception as e:
            log(f"  FETCH 失败（批次 {i}）: {e}")
            continue
        if typ != "OK":
            continue
        for item in resp:
            # UID FETCH 的返回形如 (b'1 (UID 12 BODY[HEADER.FIELDS ...] {n}', b'Subject: ...')
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            meta_raw = item[0] if isinstance(item[0], bytes) else b""
            head = item[1] if isinstance(item[1], bytes) else b""
            m_uid = re.search(rb"UID (\d+)", meta_raw)
            uid = m_uid.group(1).decode() if m_uid else None
            if not uid:
                continue
            text = head.decode("utf-8", "replace")
            m = email.message_from_string(text)
            subject = decode_mime(m.get("Subject", ""))
            from_raw = decode_mime(m.get("From", ""))
            from_name = from_raw.split("<")[0].strip().strip('"') or from_raw
            kw = match_mail(subject, from_name)
            if kw:
                matched.append((uid, subject, from_raw, m.get("Date", "")))

    log(f"  命中 {len(matched)} 封")
    for uid, subject, frm, date in matched[:50]:
        log(f"    · {subject[:60]} | 来自 {frm[:40]} | {date}")
    if len(matched) > 50:
        log(f"    · ... 其余 {len(matched) - 50} 封略")

    if not matched:
        return 0, 0
    if DRY_RUN:
        log("  试运行模式，不执行删除")
        return len(matched), 0

    deleted = 0
    for uid, subject, _, _ in matched:
        if not uid:
            continue
        try:
            typ, _ = M.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
            if typ == "OK":
                deleted += 1
        except Exception as e:
            log(f"  标记失败 uid={uid}: {e}")
    try:
        M.expunge()
        log(f"  已彻底删除 {deleted} 封")
    except Exception as e:
        log(f"  EXPUNGE 失败: {e}")
    return len(matched), deleted


def main():
    if not USER or not PASS:
        log("缺少 MAIL_USER / MAIL_PASSWORD，无法登录邮箱")
        return 2
    log(f"目标邮箱: {USER}")
    log(f"匹配关键词: {KEYWORDS} | 范围: 最近 {SCOPE_DAYS} 天 | 模式: {'试运行' if DRY_RUN else '实际删除'}")

    ctx = ssl.create_default_context()
    try:
        M = imaplib.IMAP4_SSL(HOST, PORT, ssl_context=ctx, timeout=60)
    except Exception as e:
        log(f"连接 {HOST}:{PORT} 失败: {e}")
        return 3
    try:
        typ, _ = M.login(USER, PASS)
    except imaplib.IMAP4.error as e:
        msg = str(e)
        hint = ""
        if "LOGIN" in msg.upper() or "AUTH" in msg.upper():
            hint = "（授权码错误，或 QQ 邮箱未开启 IMAP 服务）"
        log(f"登录失败: {msg}{hint}")
        return 4

    total_hit = total_del = 0
    try:
        picked, by_raw = pick_folders(M)
        log("待处理文件夹: " + ", ".join(f"{by_raw.get(p, p)}" for p in picked))
        for raw in picked:
            hit, dele = process_folder(M, raw, by_raw.get(raw, raw))
            total_hit += hit
            total_del += dele
    finally:
        try:
            M.logout()
        except Exception:
            pass

    log(f"汇总：命中 {total_hit} 封，删除 {total_del} 封")
    return 0


if __name__ == "__main__":
    sys.exit(main())
