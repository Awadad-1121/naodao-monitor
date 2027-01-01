# 脑岛（naodao.com）项目监控

盯两件事，只在发生时发邮件：

1. **新问卷上线**——首页「答题赚钱」里出现新的非加密项目（默认每 240 秒检测）
2. **名额释放**——`config.json` 里 `watch` 名单中的项目，剩余名额比上一轮变大（默认每 120 秒检测）

## 运行方式（不依赖 schedule 的频率）

- 一次 Actions 运行内部循环 165 轮 × 120 秒 ≈ **5.5 小时**，2 分钟粒度由循环本身保证；
- 运行结束用 `workflow_dispatch` **自派发**下一次，形成接力；
- 另有每 6 小时的 `schedule` 兜底，接力断了也能自己接上；
- 状态文件只在**有事件**时回写仓库，避免刷提交；超过 30 天无提交会补一次保活提交（防 schedule 被停用）。

## 配置

`config.json` 里可改周期、过滤条件、监控名单：

```json
"new_interval": 240,     // 新问卷检测周期（秒）
"quota_interval": 120,   // 名额释放检测周期（秒）
"watch": []              // 要盯名额的问卷 itemId
```

邮箱凭据放在仓库 Secrets：`MAIL_USER`、`MAIL_PASSWORD`、`MAIL_TO`，代码用环境变量覆盖（`NAODAO_MAIL_*`）。
接力用 `GH_PAT`（需要 workflow 权限）。

## 手动操作

```bash
python3 naodao_monitor.py watch add <项目ID或链接>   # 加入名额监控
python3 naodao_monitor.py watch list                 # 查看名单
python3 naodao_monitor.py check --dry-run            # 本地试跑，不发信
```

## QQ 邮箱自动清理（mail-cleanup.yml）

每天北京时间 05:00 彻底删除收件箱里发件人为「脑岛监控」「问卷监控」的通知邮件。

- 匹配规则：发件人显示名或邮件主题包含 `脑岛监控` / `问卷监控`
- 删除方式：标记 `\Deleted` 后 EXPUNGE，不进回收站，不可恢复
- 复用本仓库已有 secrets：`MAIL_USER`、`MAIL_PASSWORD`
- 手动运行：Actions → 「QQ邮箱邮件清理」→ Run workflow，默认试运行（只列出不删除），把 dry_run 选成 false 才真删
- 改关键词：手动运行时填 `keywords`，或改 `mail_cleanup.py` 里的默认值
