#!/bin/bash
# MariaDB 邏輯備份：mysqldump → gzip → gpg 加密（#29）。
# 環境變數：MARIADB_ROOT_PASSWORD（必填）、MARIADB_DATABASE（預設 exbook）、
#           MYSQL_HOST（預設 db），以及 backup_common.sh 列出的 BACKUP_* 變數。
#
# 還原：gpg --decrypt exbook_xxx.sql.gz.gpg | gunzip | mariadb -uroot -p "$DB_NAME"

set -euo pipefail
# shellcheck source=backup_common.sh
. "${BACKUP_COMMON:-/backup_common.sh}"

DB_NAME="${MARIADB_DATABASE:-exbook}"
DB_HOST="${MYSQL_HOST:-db}"

if [ -z "${MARIADB_ROOT_PASSWORD:-}" ]; then
  echo "Missing MARIADB_ROOT_PASSWORD" >&2
  exit 1
fi

OUT="$(backup_name exbook sql.gz)"

backup_begin "$OUT"
export MYSQL_PWD="$MARIADB_ROOT_PASSWORD"
# pipefail：mysqldump 失敗時整條管線失敗，不會把半份 dump 當成功
mysqldump \
  --single-transaction \
  --quick \
  --default-character-set=utf8mb4 \
  -h "$DB_HOST" \
  -uroot \
  "$DB_NAME" | gzip -c | backup_encrypt_to_partial "$OUT"

backup_finish "$OUT"
backup_prune "exbook_*.sql.gz"
