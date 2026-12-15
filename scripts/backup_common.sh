#!/bin/bash
# 備份共用函式（#29）：檔案權限只給擁有者、一律加密、失敗不留半成品、舊檔自動清理。
# 由 backup_mysql.sh / backup_redis.sh source，需在 bash 下執行。
#
# 環境變數：
#   BACKUP_PASSPHRASE      必填。gpg 對稱加密用的密語；沒設就拒絕備份（不寫出明文）
#   BACKUP_DIR             預設 /backup
#   BACKUP_RETENTION_DAYS  預設 14，超過天數的加密備份會被刪除

set -euo pipefail
umask 077

BACKUP_DIR="${BACKUP_DIR:-/backup}"
BACKUP_RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"

if [ -z "${BACKUP_PASSPHRASE:-}" ]; then
  echo "Missing BACKUP_PASSPHRASE：未設定加密密語，拒絕寫出未加密的備份" >&2
  exit 1
fi

case "$BACKUP_RETENTION_DAYS" in
  '' | *[!0-9]*)
    echo "BACKUP_RETENTION_DAYS 必須是整數" >&2
    exit 1
    ;;
esac

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

_BACKUP_WORK="$(mktemp -d)"
_BACKUP_PARTIAL=""
_backup_cleanup() {
  rm -rf "$_BACKUP_WORK"
  if [ -n "$_BACKUP_PARTIAL" ]; then
    rm -f "$_BACKUP_PARTIAL"
  fi
}
trap _backup_cleanup EXIT

# 密語寫進只有自己能讀的暫存檔，不放在指令列（ps 看得到）
printf '%s' "$BACKUP_PASSPHRASE" >"$_BACKUP_WORK/passphrase"
mkdir -p "$_BACKUP_WORK/gnupg"

# 檔名：時間戳 + 隨機字串，不能只靠時間推出檔名
backup_name() {
  local prefix="$1" ext="$2" rand
  rand="$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')"
  printf '%s/%s_%s_%s.%s.gpg' "$BACKUP_DIR" "$prefix" "$(date +%Y%m%d_%H%M%S)" "$rand" "$ext"
}

# 管線開始前呼叫：記下暫存檔路徑，失敗時由 trap 清掉
# （管線裡的函式跑在子 shell，在那裡設變數傳不回來）
backup_begin() {
  _BACKUP_PARTIAL="$1.partial"
}

# 從 stdin 讀資料，加密寫到「<目標>.partial」。
# 呼叫端確認整條管線成功後再呼叫 backup_finish 改名。
backup_encrypt_to_partial() {
  local out="$1"
  gpg --batch --yes --quiet \
    --homedir "$_BACKUP_WORK/gnupg" \
    --pinentry-mode loopback \
    --passphrase-file "$_BACKUP_WORK/passphrase" \
    --symmetric --cipher-algo AES256 \
    --s2k-digest-algo SHA512 --s2k-count 65011712 \
    --output "${out}.partial"
}

backup_finish() {
  local out="$1"
  if [ ! -s "${out}.partial" ]; then
    echo "備份檔是空的：${out}.partial" >&2
    exit 1
  fi
  mv "${out}.partial" "$out"
  _BACKUP_PARTIAL=""
  echo "Backup written: $out"
}

# 刪掉超過保留天數的加密備份與殘留的 .partial
backup_prune() {
  local pattern="$1"
  find "$BACKUP_DIR" -maxdepth 1 -type f \
    \( -name "${pattern}.gpg" -o -name "${pattern}.gpg.partial" \) \
    -mtime +"$BACKUP_RETENTION_DAYS" -print -delete
}
