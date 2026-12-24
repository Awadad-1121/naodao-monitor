#!/bin/bash
# 脑岛监控持续巡检：单次 Actions 运行内部循环，靠"轮次"而不是 schedule 频率保证 2 分钟粒度
# 触发（self-dispatch 接力 + 每 6 小时兜底 cron）只负责让下一次运行接上
set -u

ROUNDS="${ROUNDS:-165}"          # 165 轮 × 120 秒 ≈ 5.5 小时
INTERVAL="${INTERVAL:-120}"      # 抓取节拍，取 new/quota 两个周期里较小的那个
BRANCH="${BRANCH:-main}"

START_TS=$(date +%s)
echo "持续巡检启动：${ROUNDS} 轮 × ${INTERVAL} 秒 ≈ $((ROUNDS * INTERVAL / 60)) 分钟"

git checkout -B "$BRANCH" "origin/$BRANCH" >/dev/null 2>&1 || echo "分支切换跳过"

commit_state() {
    local reason="$1"
    if [ -d .git/rebase-merge ] || [ -d .git/rebase-apply ]; then
        git rebase --abort >/dev/null 2>&1 || true
    fi
    git add state.json config.json
    if git diff --cached --quiet; then
        return 0
    fi
    git config user.name "naodao-monitor-bot"
    git config user.email "actions@users.noreply.github.com"
    git commit -m "chore: ${reason} $(date -u '+%Y-%m-%d %H:%M UTC')" >/dev/null 2>&1 || true
    git pull --rebase --autostash origin "$BRANCH" >/dev/null 2>&1 || {
        if [ -d .git/rebase-merge ] || [ -d .git/rebase-apply ]; then
            git rebase --abort >/dev/null 2>&1 || true
        fi
    }
    if git push origin "HEAD:$BRANCH" >/dev/null 2>&1; then
        echo "状态已推送"
    else
        echo "推送失败，留到下一轮再推"
    fi
}

for i in $(seq 1 "$ROUNDS"); do
    ELAPSED=$(( $(date +%s) - START_TS ))
    echo ""
    echo "===== 第 ${i}/${ROUNDS} 轮 | 已运行 ${ELAPSED}s | $(date -u '+%Y-%m-%d %H:%M:%S UTC') ====="

    # 每轮把仓库里最新的 config.json 同步下来：改 watch 名单不用等下一次运行
    if git fetch -q origin "$BRANCH" 2>/dev/null; then
        git checkout -q "origin/$BRANCH" -- config.json 2>/dev/null || true
    fi

    rm -f .has_event
    if python3 naodao_monitor.py check --flag-out .has_event; then
        HAS=$(cat .has_event 2>/dev/null || echo 0)
    else
        echo "本轮执行异常，继续下一轮"
        HAS=0
    fi
    [ -z "$HAS" ] && HAS=0

    # 只有真的发生了新问卷 / 名额释放 / 下线，才把状态回写仓库
    if [ "$HAS" = "1" ]; then
        commit_state "更新监控状态（有事件）"
    fi

    # 保活：仓库连续 60 天无提交会被停用 schedule，超过 30 天补一次
    if [ $((i % 50)) -eq 0 ]; then
        LAST_TS=$(git log -1 --format=%ct -- state.json 2>/dev/null || echo 0)
        if [ $(( ($(date +%s) - LAST_TS) / 86400 )) -ge 30 ]; then
            git commit --allow-empty -m "chore: 保活提交 $(date -u '+%Y-%m-%d')" >/dev/null 2>&1 || true
            git push origin "HEAD:$BRANCH" >/dev/null 2>&1 || true
            echo "保活提交已推送"
        fi
    fi

    if [ "$i" -lt "$ROUNDS" ]; then
        sleep "$INTERVAL"
    fi
done

echo ""
echo "===== 循环结束，共 ${ROUNDS} 轮，耗时 $(( $(date +%s) - START_TS ))s ====="
