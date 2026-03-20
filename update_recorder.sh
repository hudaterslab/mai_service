#!/bin/bash

# =========================================================
#   INSTALL RECORDER + USB_MANAGER 통합 설치 스크립트
# =========================================================

USERNAME="recomputer"
SOURCE_DIR="/home/$USERNAME/Documents"
TARGET_DIR="/mnt/ssd/video_save"

RECORDER_SERVICE="my_recorder.service"
USB_SERVICE="usb_manager.service"

GREEN='\033[0;32m'
RED='\033[0;31m'
NC='\033[0m'

echo -e "${GREEN}>>> Recorder & USB Manager 통합 설치 시작...${NC}"

# ---------------------------------------------------------
# 0. SSD 마운트 확인
# ---------------------------------------------------------
if [ ! -d "/mnt/ssd" ]; then
    echo -e "${RED}Error: /mnt/ssd 디렉토리가 존재하지 않습니다.${NC}"
    echo "SSD가 마운트되어 있는지 확인해주세요."
    exit 1
fi

# ---------------------------------------------------------
# 1. 작업 디렉토리 준비
# ---------------------------------------------------------
echo ">>> 작업 디렉토리 생성: $TARGET_DIR"
sudo mkdir -p "$TARGET_DIR/logs"
sudo mkdir -p "$TARGET_DIR"

# ---------------------------------------------------------
# 2. Python 파일 복사
# ---------------------------------------------------------
echo ">>> Python 파일 복사"
sudo cp "$SOURCE_DIR/multi_logger.py" "$TARGET_DIR/"
sudo cp "$SOURCE_DIR/rtsp_recorder_v1.py" "$TARGET_DIR/"
sudo cp "$SOURCE_DIR/usb_manager.py" "$TARGET_DIR/"

# ---------------------------------------------------------
# 3. start_recorder.sh 생성
# ---------------------------------------------------------
echo ">>> start_recorder.sh 생성"

cat <<EOF | sudo tee "$TARGET_DIR/start_recorder.sh" > /dev/null
#!/bin/bash

BASE_DIR="$TARGET_DIR"
cd "\$BASE_DIR"

echo "Starting rtsp_recorder.py ..."
/usr/bin/python3 "\$BASE_DIR/rtsp_recorder_v1.py" >> "\$BASE_DIR/rtsp_recorder_startup.log" 2>&1 &

echo "Starting multi_logger.py ..."
/usr/bin/python3 "\$BASE_DIR/multi_logger.py" >> "\$BASE_DIR/multi_logger_startup.log" 2>&1 &

echo "Recorder services started."
EOF

sudo chmod +x "$TARGET_DIR/start_recorder.sh"

# ---------------------------------------------------------
# 4. recorder systemd 서비스 생성
# ---------------------------------------------------------
echo ">>> recorder 서비스 생성: $RECORDER_SERVICE"

cat <<EOF | sudo tee /etc/systemd/system/$RECORDER_SERVICE > /dev/null
[Unit]
Description=Recorder Launcher (SSD Storage)
After=network-online.target
RequiresMountsFor=/mnt/ssd

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=$TARGET_DIR
ExecStart=/bin/bash $TARGET_DIR/start_recorder.sh
User=root
Group=root

[Install]
WantedBy=multi-user.target
EOF

# ---------------------------------------------------------
# 5. USB Manager 서비스 생성
# ---------------------------------------------------------
echo ">>> USB Manager 서비스 생성: $USB_SERVICE"

cat <<EOF | sudo tee /etc/systemd/system/$USB_SERVICE > /dev/null
[Unit]
Description=USB Auto Copy & Recorder Auto-Update Manager
After=multi-user.target

[Service]
Type=simple
User=root
Group=root
ExecStart=/usr/bin/python3 $TARGET_DIR/usb_manager.py
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

# ---------------------------------------------------------
# 6. Python 의존성 설치
# ---------------------------------------------------------
echo -e "${GREEN}>>> Python 패키지 설치 확인${NC}"

if ! command -v pip3 &> /dev/null; then
    sudo apt-get update
    sudo apt-get install -y python3-pip
fi

sudo apt-get install -y python3-serial python3-alsaaudio python3-pyudev || \
pip3 install pyserial pyalsaaudio pyudev

# ---------------------------------------------------------
# 7. 서비스 등록 및 실행
# ---------------------------------------------------------
echo -e "${GREEN}>>> 서비스 등록 및 실행${NC}"

sudo systemctl daemon-reload

sudo systemctl enable $RECORDER_SERVICE
sudo systemctl restart $RECORDER_SERVICE

sudo systemctl enable $USB_SERVICE
sudo systemctl restart $USB_SERVICE

# ---------------------------------------------------------
# 8. 상태 확인
# ---------------------------------------------------------
echo ">>> Recorder 서비스 상태"
systemctl status $RECORDER_SERVICE --no-pager

echo ">>> USB Manager 서비스 상태"
systemctl status $USB_SERVICE --no-pager

echo -e "${GREEN}>>> 완성!! 모든 서비스가 자동으로 실행됩니다.${NC}"
echo "저장 경로: $TARGET_DIR"
echo "USB 매니저 자동 업데이트 활성화됨"
