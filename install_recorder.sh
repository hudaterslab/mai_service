#!/bin/bash

# --- 설정 변수 ---
USERNAME="recomputer"
SOURCE_DIR="/home/$USERNAME/Documents"
TARGET_DIR="/mnt/ssd/video_save"

RECORDER_SERVICE="my_recorder.service"
USB_SERVICE="usb_manager.service"

GREEN='\033[0;32m'
RED='\033[0;31m'
NC='\033[0m'

echo -e "${GREEN}>>> SSD 경로(/mnt/ssd)에 설치를 시작합니다...${NC}"

# 0. SSD 마운트 확인
if [ ! -d "/mnt/ssd" ]; then
    echo -e "${RED}Error: /mnt/ssd 디렉토리가 존재하지 않습니다.${NC}"
    exit 1
fi

# 1. 작업 디렉토리 생성
echo "작업 디렉토리 생성: $TARGET_DIR"
sudo mkdir -p "$TARGET_DIR/logs"

# 2. 파일 복사
echo "파일 복사 중..."
sudo cp "$SOURCE_DIR/multi_logger.py" "$TARGET_DIR/"
sudo cp "$SOURCE_DIR/rtsp_recorder_v1.py" "$TARGET_DIR/"
sudo cp "$SOURCE_DIR/usb_manager.py" "$TARGET_DIR/"   # USB 관리자 추가

# 3. start_recorder.sh 생성
echo "start_recorder.sh 생성합니다..."

cat <<EOF | sudo tee "$TARGET_DIR/start_recorder.sh" > /dev/null
#!/bin/bash
BASE_DIR="$TARGET_DIR"
cd "\$BASE_DIR"

/usr/bin/python3 "\$BASE_DIR/rtsp_recorder_v1.py" >> "\$BASE_DIR/rtsp_recorder_startup.log" 2>&1 &
/usr/bin/python3 "\$BASE_DIR/multi_logger.py"     >> "\$BASE_DIR/multi_logger_startup.log" 2>&1 &
EOF

sudo chmod +x "$TARGET_DIR/start_recorder.sh"


# 4. Python 라이브러리 설치
echo -e "${GREEN}>>> Python 라이브러리 설치 확인...${NC}"
sudo apt-get install -y python3-pip
sudo apt-get install -y python3-serial python3-alsaaudio || pip3 install pyserial pyalsaaudio


# 5. Recorder 서비스 생성
echo -e "${GREEN}>>> recorder systemd 서비스 생성 중...${NC}"
cat <<EOF | sudo tee /etc/systemd/system/$RECORDER_SERVICE > /dev/null
[Unit]
Description=Start RTSP Recorder and Logger
After=network-online.target
Wants=network-online.target
RequiresMountsFor=/mnt/ssd

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=$TARGET_DIR
ExecStart=$TARGET_DIR/start_recorder.sh
User=root
Group=root
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF


# 6. USB Manager 서비스 생성 (USB 업데이트 자동 실행)
echo -e "${GREEN}>>> usb_manager systemd 서비스 생성 중...${NC}"
cat <<EOF | sudo tee /etc/systemd/system/$USB_SERVICE > /dev/null
[Unit]
Description=USB Manager for Auto Update and Auto Copy
After=multi-user.target
RequiresMountsFor=/mnt/ssd

[Service]
Type=simple
WorkingDirectory=$TARGET_DIR
ExecStart=/usr/bin/python3 $TARGET_DIR/usb_manager.py
Restart=always
RestartSec=3

User=root
Group=root

[Install]
WantedBy=multi-user.target
EOF


# 7. 서비스 등록 및 시작
echo -e "${GREEN}>>> 서비스를 등록하고 시작합니다...${NC}"
sudo systemctl daemon-reload
sudo systemctl enable $RECORDER_SERVICE
sudo systemctl restart $RECORDER_SERVICE

sudo systemctl enable $USB_SERVICE
sudo systemctl restart $USB_SERVICE

# 8. 완료 안내
echo -e "${GREEN}=========================================${NC}"
echo -e "${GREEN}설치 완료! 서비스 상태를 확인합니다.${NC}"
systemctl status $RECORDER_SERVICE --no-pager
systemctl status $USB_SERVICE --no-pager
echo "------------------------------------------------"
echo "실행 중인 recorder/usb_manager 프로세스:"
ps aux | grep -E 'rtsp_recorder|multi_logger|usb_manager' | grep -v grep
echo -e "${GREEN}=========================================${NC}"
