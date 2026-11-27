#!/bin/bash
# =====================================================================
#  pj-server 자동 설치 (Ubuntu 24.04 ARM, 처음 켜질 때 1번 실행)
#  - 비밀값은 이 파일에 없음. 서버 만들 때 /etc/pj/secrets.env 로 들어옴
#  - 진행 상황은 텔레그램으로 알림, 기록은 /var/log/pj-bootstrap.log
# =====================================================================
set -uo pipefail
exec > >(tee -a /var/log/pj-bootstrap.log) 2>&1
echo "=== pj-bootstrap 시작 $(date) ==="

[ -f /etc/pj/secrets.env ] && source /etc/pj/secrets.env
b64() { [ -n "${1:-}" ] && echo "$1" | base64 -d; }
TG_TOKEN=$(b64 "${TG_TOKEN_B64:-}"); TG_CHAT=$(b64 "${TG_CHAT_B64:-}")
tg() {
  [ -z "$TG_TOKEN" ] && { echo "[tg] $1"; return; }
  curl -s -X POST "https://api.telegram.org/bot${TG_TOKEN}/sendMessage" \
       -d chat_id="$TG_CHAT" --data-urlencode text="$1" > /dev/null || true
}
REPO_SSH="git@github.com:jinwoo5088-dev/pjcompany.git"
APP=/home/pj/pjcompany

tg "🛠 pj-server 자동 설치를 시작해요 (10~20분)."

# ---------- 1. 기본 설정 ----------
timedatectl set-timezone Asia/Seoul
if ! swapon --show | grep -q /swapfile; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y git curl ca-certificates python3-venv python3-pip iptables-persistent

# ---------- 2. Tailscale (폰·PC에서 안전하게 접속) ----------
curl -fsSL https://tailscale.com/install.sh | sh
TS_AUTHKEY=$(b64 "${TS_AUTHKEY_B64:-}")
if [ -n "$TS_AUTHKEY" ]; then
  tailscale up --authkey="$TS_AUTHKEY" --hostname=pj-server --ssh || true
fi
# 오라클 기본 방화벽이 tailscale 접속까지 막지 않도록 허용 (공개 인터넷 포트는 그대로 닫혀 있음)
iptables -C INPUT -i tailscale0 -j ACCEPT 2>/dev/null || iptables -I INPUT 1 -i tailscale0 -j ACCEPT
netfilter-persistent save || true
TSIP=$(tailscale ip -4 2>/dev/null | head -1)

# ---------- 3. Open WebUI (도커) ----------
if ! command -v docker >/dev/null; then curl -fsSL https://get.docker.com | sh; fi
docker inspect open-webui >/dev/null 2>&1 || \
  docker run -d --name open-webui --restart always -p 3000:8080 \
    -v open-webui:/app/backend/data ghcr.io/open-webui/open-webui:main

# ---------- 4. PJ Company 코드 받기 (GitHub 배포 키) ----------
id pj >/dev/null 2>&1 || useradd -m -s /bin/bash pj
sudo -u pj mkdir -p /home/pj/.ssh
[ -f /home/pj/.ssh/id_ed25519 ] || sudo -u pj ssh-keygen -t ed25519 -N "" -f /home/pj/.ssh/id_ed25519 -C pj-server
sudo -u pj bash -c 'ssh-keyscan -t ed25519 github.com >> ~/.ssh/known_hosts 2>/dev/null'
PUB=$(cat /home/pj/.ssh/id_ed25519.pub)
if [ ! -d "$APP/.git" ]; then
  tg "🔑 PJ Company 코드를 받으려면 이 배포 키를 pjcompany 저장소에 등록해야 해요 (Claude에게 '배포 키 등록해줘'라고 하세요):
$PUB"
  n=0
  until sudo -u pj git clone -q "$REPO_SSH" "$APP" 2>/dev/null; do
    n=$((n+1)); [ $((n % 60)) -eq 0 ] && tg "⏳ 아직 배포 키를 기다리는 중이에요 ($((n/60))시간째)"
    sleep 60
  done
  tg "📦 PJ Company 코드를 받았어요."
fi

# ---------- 5. 파이썬 환경 ----------
sudo -u pj python3 -m venv "$APP/.venv"
sudo -u pj "$APP/.venv/bin/pip" install -q --upgrade pip
sudo -u pj "$APP/.venv/bin/pip" install -q -r "$APP/requirements.txt"
[ -f "$APP/services/holdings/requirements.txt" ] && \
  sudo -u pj "$APP/.venv/bin/pip" install -q -r "$APP/services/holdings/requirements.txt"

# ---------- 6. 비밀 설정 파일 ----------
PJ_ENV=$(b64 "${PJ_ENV_B64:-}")
if [ -n "$PJ_ENV" ] && [ ! -f "$APP/.env" ]; then
  printf '%s\n' "$PJ_ENV" > "$APP/.env"
  grep -q '^PJ_USE_CLAUDE_CODE' "$APP/.env" || echo 'PJ_USE_CLAUDE_CODE=1' >> "$APP/.env"
fi
[ -f "$APP/.env" ] || cp "$APP/.env.example" "$APP/.env"
chown pj:pj "$APP/.env"; chmod 600 "$APP/.env"
sudo -u pj mkdir -p "$APP/data"

HCFG="$APP/services/holdings/config.ini"
if [ ! -f "$HCFG" ]; then
  cat > "$HCFG" <<EOF
[키움]
appkey = $(b64 "${KIWOOM_APPKEY_B64:-}")
secretkey = $(b64 "${KIWOOM_SECRETKEY_B64:-}")

[텔레그램]
봇토큰 = $TG_TOKEN
채팅ID = $TG_CHAT

[감시]
간격분 = 5
시작 = 09:00
끝 = 15:30
알림단계 = 2
추가종목 =
제외종목 =
EOF
  chown pj:pj "$HCFG"; chmod 600 "$HCFG"
fi

# ---------- 7. 서비스 등록 (재부팅해도 자동 시작) ----------
cat > /etc/systemd/system/pjcompany.service <<EOF
[Unit]
Description=PJ Company
After=network-online.target
[Service]
User=pj
WorkingDirectory=$APP
ExecStart=$APP/.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/pj-holdings.service <<EOF
[Unit]
Description=보유종목 1:2:6 단계 알림
After=network-online.target
[Service]
User=pj
WorkingDirectory=$APP/services/holdings
ExecStart=$APP/.venv/bin/python monitor_126.py
Restart=always
RestartSec=30
[Install]
WantedBy=multi-user.target
EOF

# GitHub가 바뀌면 2분 안에 자동 반영
cat > /etc/systemd/system/pj-update.service <<EOF
[Unit]
Description=PJ Company GitHub 자동 반영
[Service]
Type=oneshot
ExecStart=/bin/bash $APP/deploy/pj-update.sh
EOF
cat > /etc/systemd/system/pj-update.timer <<EOF
[Unit]
Description=2분마다 GitHub 확인
[Timer]
OnBootSec=2min
OnUnitActiveSec=2min
[Install]
WantedBy=timers.target
EOF

# 매일 저녁 서버 상태 보고
cat > /etc/systemd/system/pj-report.service <<EOF
[Unit]
Description=서버 상태 텔레그램 보고
[Service]
Type=oneshot
ExecStart=/bin/bash $APP/deploy/pj-report.sh
EOF
cat > /etc/systemd/system/pj-report.timer <<EOF
[Unit]
Description=매일 21:07 상태 보고
[Timer]
OnCalendar=*-*-* 21:07:00
Persistent=true
[Install]
WantedBy=timers.target
EOF

mkdir -p /etc/pj
printf 'TG_TOKEN=%s\nTG_CHAT=%s\n' "$TG_TOKEN" "$TG_CHAT" > /etc/pj/tg.env; chmod 600 /etc/pj/tg.env

systemctl daemon-reload
systemctl enable --now pjcompany pj-holdings pj-update.timer pj-report.timer

# ---------- 8. 끝 ----------
PUBIP=$(curl -s https://ifconfig.me || echo "?")
sleep 5
OK_PJ=$(systemctl is-active pjcompany); OK_H=$(systemctl is-active pj-holdings)
tg "✅ pj-server 설치 완료!
• PJ Company: http://${TSIP:-pj-server}:8000 ($OK_PJ)
• Open WebUI: http://${TSIP:-pj-server}:3000
• 보유종목 알림: $OK_H
(위 주소는 Tailscale이 켜진 폰·PC에서 열려요)

📌 할 일: 키움 REST API에 이 서버 IP를 등록해 주세요 → $PUBIP"
echo "=== pj-bootstrap 끝 $(date) ==="
