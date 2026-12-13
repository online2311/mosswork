#!/usr/bin/env bash
# =============================================================================
# mosswork 容器入口脚本
#
# 环境变量:
#   HOME                      — 必须为 /data，使 ~/.mosswork 映射到数据卷
#   MOSSWORK_DEFAULT_PASSWORD    — 首次管理员密码（须 ≥8 位且含字母和数字；
#                               不设置则自动生成随机密码，凭据写入
#                               /data/.mosswork/credential.txt）
#   MOSSWORK_ADMIN_USERNAME      — 首次管理员用户名（默认: admin）
#   MOSSWORK_ADMIN_DISPLAY_NAME  — 可选显示名
#   MOSSWORK_PORT                — 服务端口（默认: 8088）
#
# 密码兜底（修复 issue #502）：应用侧密码策略带常见弱密码黑名单（含
# Mosswork123），旧版默认密码会让 mosswork init 报 "password is too common"
# 退出、容器反复重启。现在：未设置密码时自动生成随机强密码；指定的
# 密码被策略拒绝时也自动改用随机密码重试，保证容器一定能完成首次初始化。
# =============================================================================
set -euo pipefail

export HOME="${HOME:-/data}"
MOSSWORK_HOME="${MOSSWORK_HOME:-${HOME}/.mosswork}"
export MOSSWORK_HOME
DB_FILE="${MOSSWORK_HOME}/mosswork.db"
CREDENTIAL_FILE="${MOSSWORK_HOME}/credential.txt"
ADMIN_USERNAME="${MOSSWORK_ADMIN_USERNAME:-admin}"
ADMIN_DISPLAY_NAME="${MOSSWORK_ADMIN_DISPLAY_NAME:-Admin}"
PORT="${MOSSWORK_PORT:-8088}"

# 生成随机密码（首字符字母、末字符数字，避开易混淆字符）。
mosswork_random_password() {
    local letters='abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ'
    local digits='23456789'
    local all="${letters}${digits}" n=16 out="" i b
    b="$(od -An -N1 -tu1 /dev/urandom 2>/dev/null | tr -d '[:space:]')"
    out="${letters:$((b % ${#letters})):1}"
    for ((i = 1; i < n - 1; i++)); do
        b="$(od -An -N1 -tu1 /dev/urandom 2>/dev/null | tr -d '[:space:]')"
        out+="${all:$((b % ${#all})):1}"
    done
    b="$(od -An -N1 -tu1 /dev/urandom 2>/dev/null | tr -d '[:space:]')"
    out+="${digits:$((b % ${#digits})):1}"
    printf '%s' "$out"
}

DEFAULT_PASSWORD="${MOSSWORK_DEFAULT_PASSWORD:-}"

# PostgreSQL never creates mosswork.db. Probe the users table instead of
# treating a missing SQLite file as "first boot" on every container restart.
postgres_initialized() {
    python - <<'PY'
import sys

from octop.config import load_config
from octop.infra.db.bootstrap import control_plane_has_user
from octop.infra.db.factory import open_database
from octop.infra.utils.paths import PathLayout

paths = PathLayout.from_env()
try:
    db = open_database(load_config(paths.config), paths)
except Exception:
    sys.exit(1)
try:
    sys.exit(0 if control_plane_has_user(db) else 1)
finally:
    db.close()
PY
}

SHOULD_INIT=0
if [ -n "${MOSSWORK_DATABASE_URL:-}" ]; then
    if postgres_initialized; then
        echo "[entrypoint] PostgreSQL 已有用户，跳过 mosswork init。"
    else
        echo "[entrypoint] PostgreSQL 尚未初始化，正在执行 mosswork init..."
        SHOULD_INIT=1
    fi
elif [ ! -f "$DB_FILE" ]; then
    echo "[entrypoint] 首次启动，正在初始化 mosswork..."
    SHOULD_INIT=1
fi

if [ "$SHOULD_INIT" -eq 1 ]; then

    if [ -z "$DEFAULT_PASSWORD" ]; then
        DEFAULT_PASSWORD="$(mosswork_random_password)"
        echo "[entrypoint] 未设置 MOSSWORK_DEFAULT_PASSWORD，已自动生成随机密码。"
    fi

    init_log="$(mktemp)"
    init_skipped=0
    run_init() {
        mosswork init \
            --yes \
            --admin-username "$ADMIN_USERNAME" \
            --admin-password "$DEFAULT_PASSWORD" \
            ${ADMIN_DISPLAY_NAME:+--admin-display-name "$ADMIN_DISPLAY_NAME"} \
            >"$init_log" 2>&1
    }
    if ! run_init; then
        if grep -qiE 'password is too common|password too short|password must include' "$init_log"; then
            echo "[entrypoint] 指定的初始密码未通过应用密码策略（过弱或过于常见），改用随机密码重试 ..."
            DEFAULT_PASSWORD="$(mosswork_random_password)"
            if ! run_init; then
                cat "$init_log" >&2 || true
                rm -f "$init_log"
                echo "[entrypoint] 初始化失败，请检查上方日志。" >&2
                exit 1
            fi
        else
            if [ -n "${MOSSWORK_DATABASE_URL:-}" ] && grep -qiE 'username .+ already exists|already exists and is not empty' "$init_log"; then
                init_skipped=1
                echo "[entrypoint] PostgreSQL 已初始化，跳过重复创建管理员。"
            else
                cat "$init_log" >&2 || true
                rm -f "$init_log"
                echo "[entrypoint] 初始化失败（不是密码策略问题）。若数据目录已有文件但没有 mosswork.db，请检查卷挂载。" >&2
                exit 1
            fi
        fi
    fi
    rm -f "$init_log"

    if [ "$init_skipped" -eq 1 ]; then
        echo "[entrypoint] 保留已有管理员凭据，不重写 $CREDENTIAL_FILE。"
    else
    cat > "$CREDENTIAL_FILE" << EOF
mosswork Login Credential
======================
URL:      http://<host>:${PORT}
Username: ${ADMIN_USERNAME}
Password: ${DEFAULT_PASSWORD}

Please change this password after first login!
  - Via Web: avatar menu → Change password
  - Via CLI: docker exec -it <container> mosswork user passwd --username $ADMIN_USERNAME

This file is rewritten whenever the initial password is (re)generated here.
If you changed the password inside the Web console, that password wins.
EOF
    chmod 600 "$CREDENTIAL_FILE"
    echo "[entrypoint] 凭据已保存至: $CREDENTIAL_FILE"
    fi
fi

if [ $# -eq 0 ]; then
    echo "[entrypoint] 正在启动 mosswork，端口 $PORT..."
    exec mosswork run --host 0.0.0.0 --port "$PORT"
fi

if [ "$1" = "mosswork" ]; then
    echo "[entrypoint] 执行命令: $*"
    exec "$@"
fi

echo "[entrypoint] 执行命令: $*"
exec "$@"
