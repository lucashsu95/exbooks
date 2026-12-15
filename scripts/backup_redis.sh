#!/bin/bash
# Redis 備份：把 redis_data（AOF 與 RDB）打包 → gpg 加密（#29）。
# 在 mariadb 映像裡跑（有 gpg），redis_data 以唯讀掛在 /data，不需要連線 Redis。
# Redis 只放快取與 Celery 佇列，檔案層級的複本足夠；AOF 尾端不完整時 Redis 會自動略過。
# 環境變數：REDIS_DATA_DIR（預設 /data），以及 backup_common.sh 列出的 BACKUP_* 變數。
#
# 還原：停掉 redis 後，gpg --decrypt exbook_redis_xxx.tar.gz.gpg | tar -xz -C <redis_data 目錄>

set -euo pipefail
# shellcheck source=backup_common.sh
. "${BACKUP_COMMON:-/backup_common.sh}"

REDIS_DATA_DIR="${REDIS_DATA_DIR:-/data}"
OUT="$(backup_name exbook_redis tar.gz)"

backup_begin "$OUT"
# Redis 執行中檔案可能邊讀邊變，GNU tar 此時回傳 1（只是警告），2 以上才是真的失敗
set +e
tar --warning=no-file-changed -C "$REDIS_DATA_DIR" -czf - . | backup_encrypt_to_partial "$OUT"
statuses=("${PIPESTATUS[@]}")
set -e
if [ "${statuses[0]}" -gt 1 ] || [ "${statuses[1]}" -ne 0 ]; then
  echo "Redis 備份失敗（tar=${statuses[0]}, gpg=${statuses[1]}）" >&2
  exit 1
fi

backup_finish "$OUT"
backup_prune "exbook_redis_*.tar.gz"
