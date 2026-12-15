#!/bin/bash
set -e

# 用法：
#   docker-entrypoint.sh                 → web：migrate、collectstatic、啟動 Gunicorn
#   docker-entrypoint.sh <指令> [參數…]  → 只等資料庫，然後執行該指令
#                                          （celery worker / beat 走這條，見 docker-compose.yml）
#
# 以前不管 compose 給什麼 command 都會跑 Gunicorn，celery_worker、celery_beat
# 兩個容器其實都在跑網站，排程與背景通知從來沒有執行過。

echo "Waiting for database..."
python << 'EOF'
import time, os, socket
host = os.environ.get("DB_HOST", "db")
port = int(os.environ.get("DB_PORT", 3306))
for i in range(30):
    try:
        sock = socket.create_connection((host, port), timeout=2)
        sock.close()
        print(f"Database at {host}:{port} is ready.")
        break
    except OSError:
        print(f"Waiting for {host}:{port}... ({i+1}/30)")
        time.sleep(2)
else:
    print("Database not available after 60s, starting anyway...")
EOF

if [ "$#" -gt 0 ]; then
    # migrate 只由 web 執行，避免多個容器同時跑 migration
    echo "Starting: $*"
    exec "$@"
fi

echo "Running migrations..."
python manage.py migrate --noinput

echo "Collecting static files..."
python manage.py collectstatic --noinput

echo "Starting Gunicorn..."
# 不開 gunicorn access log：它會記下完整網址（含密碼重設、信箱驗證連結裡的 key）與 Referer。
# 每個請求已由 core.middleware.request_logging 記錄（方法、遮罩後路徑、狀態、耗時、使用者）。
exec gunicorn exbook.wsgi:application \
    --bind 0.0.0.0:8000 \
    --workers "${GUNICORN_WORKERS:-3}" \
    --worker-class gevent \
    --worker-connections 1000 \
    --timeout 120 \
    --error-logfile -
