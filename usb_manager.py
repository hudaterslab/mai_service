import pyudev
import shutil
import os
import time
from datetime import datetime, timedelta
import logging
from logging.handlers import TimedRotatingFileHandler

# ============================
# SETTINGS
# ============================
SOURCE_FOLDER = "/mnt/ssd/video"
LOG_SOURCE_FOLDER = "/mnt/ssd/log"
USB_BASE_MOUNT = "/media/recomputer"

AUTO_COPY_INTERVAL = 180
RECORDER_SERVICE_NAME = "my_recorder.service"
TARGET_RECORDER_PATH = "/mnt/ssd/video_save/rtsp_recorder_v1.py"

LOG_RETENTION_DAYS = 10

USB_MAX_USAGE = 93
SSD_MAX_USAGE = 85
MIN_FREE_GB = 10

# ============================
# LOGGER
# ============================
LOG_DIR = "/mnt/ssd/log"
os.makedirs(LOG_DIR, exist_ok=True)

logger = logging.getLogger("usb_manager")
logger.setLevel(logging.INFO)

formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

file_handler = TimedRotatingFileHandler(
    os.path.join(LOG_DIR, "usb_manager.log"),
    when="midnight",
    backupCount=LOG_RETENTION_DAYS
)
file_handler.setFormatter(formatter)

logger.addHandler(file_handler)
logger.addHandler(logging.StreamHandler())

# ============================
# DISK
# ============================
def get_disk_usage_percent(path):
    total, used, free = shutil.disk_usage(path)
    return (used / total) * 100


def get_free_space_gb(path):
    total, used, free = shutil.disk_usage(path)
    return free / (1024**3)


def delete_oldest_files(base_path, required_free_gb):
    files = []

    for root, _, fs in os.walk(base_path):
        for f in fs:
            try:
                fp = os.path.join(root, f)
                files.append((fp, os.path.getmtime(fp)))
            except:
                continue

    files.sort(key=lambda x: x[1])  # 오래된 순

    for f, _ in files:
        if get_free_space_gb(base_path) >= required_free_gb:
            break
        try:
            os.remove(f)
            logger.info(f"Deleted(old): {f}")
        except:
            pass


# ============================
# RECORDER
# ============================
def stop_recorder():
    os.system(f"systemctl stop {RECORDER_SERVICE_NAME}")


def start_recorder():
    os.system(f"systemctl start {RECORDER_SERVICE_NAME}")


# ============================
# UPDATE
# ============================
def update_recorder_from_usb(usb_path):
    update_dir = os.path.join(usb_path, "update")

    if not os.path.isdir(update_dir):
        return False

    py_files = [f for f in os.listdir(update_dir) if f.endswith(".py")]
    if not py_files:
        return False

    update_file = os.path.join(update_dir, py_files[0])

    try:
        stop_recorder()

        if os.path.exists(TARGET_RECORDER_PATH):
            backup = TARGET_RECORDER_PATH + ".bak"
            shutil.copy2(TARGET_RECORDER_PATH, backup)

        shutil.copy2(update_file, TARGET_RECORDER_PATH)
        logger.info("Recorder updated")

        return True

    except Exception as e:
        logger.error(f"Update fail: {e}")
        return False

    finally:
        start_recorder()


# ============================
# SMART COPY (블랙박스 핵심)
# ============================
def smart_copy(src_root, dst_root, usb_path):

    cutoff = datetime.now() - timedelta(minutes=1)

    file_list = []

    for root, _, files in os.walk(src_root):
        for f in files:
            src = os.path.join(root, f)
            try:
                mtime = os.path.getmtime(src)
                file_list.append((src, mtime))
            except:
                continue

    # 🔥 최신 파일 우선
    file_list.sort(key=lambda x: x[1], reverse=True)

    for src, mtime in file_list:

        if datetime.fromtimestamp(mtime) >= cutoff:
            continue

        rel = os.path.relpath(src, src_root)
        dst = os.path.join(dst_root, rel)

        os.makedirs(os.path.dirname(dst), exist_ok=True)

        if os.path.exists(dst) and os.path.getsize(src) == os.path.getsize(dst):
            continue

        # 🔥 공간 부족 시 즉시 정리
        if get_disk_usage_percent(usb_path) >= USB_MAX_USAGE:
            logger.warning("USB FULL → delete old data")
            delete_oldest_files(usb_path, MIN_FREE_GB)

        try:
            shutil.copy2(src, dst)
            logger.info(f"Copied: {src}")
        except Exception as e:
            logger.error(f"Copy fail: {e}")
            return False

    return True


# ============================
# USB
# ============================
def find_mounted_usb_paths():
    result = []
    if os.path.exists(USB_BASE_MOUNT):
        for e in os.listdir(USB_BASE_MOUNT):
            p = os.path.join(USB_BASE_MOUNT, e)
            if os.path.ismount(p):
                result.append(p)
    return result


# ============================
# INITIAL
# ============================
connected = find_mounted_usb_paths()

for usb in connected:
    if not update_recorder_from_usb(usb):
        stop_recorder()
        smart_copy(SOURCE_FOLDER, usb, usb)
        smart_copy(LOG_SOURCE_FOLDER, os.path.join(usb, "log"), usb)
        start_recorder()
    else:
        smart_copy(SOURCE_FOLDER, usb, usb)
        smart_copy(LOG_SOURCE_FOLDER, os.path.join(usb, "log"), usb)


# ============================
# MONITOR
# ============================
context = pyudev.Context()
monitor = pyudev.Monitor.from_netlink(context)
monitor.filter_by(subsystem="block", device_type="disk")

last = time.time()

while True:
    device = monitor.poll(timeout=1)

    if device and device.action == "add" and device.properties.get("ID_BUS") == "usb":
        time.sleep(2)

        for usb in find_mounted_usb_paths():
            if usb not in connected:
                connected.append(usb)

                if not update_recorder_from_usb(usb):
                    stop_recorder()
                    smart_copy(SOURCE_FOLDER, usb, usb)
                    smart_copy(LOG_SOURCE_FOLDER, os.path.join(usb, "log"), usb)
                    start_recorder()
                else:
                    smart_copy(SOURCE_FOLDER, usb, usb)
                    smart_copy(LOG_SOURCE_FOLDER, os.path.join(usb, "log"), usb)

    if device and device.action == "remove":
        connected = find_mounted_usb_paths()

    if time.time() - last >= AUTO_COPY_INTERVAL:
        for usb in connected[:]:
            if not smart_copy(SOURCE_FOLDER, usb, usb):
                connected.remove(usb)
                continue
            smart_copy(LOG_SOURCE_FOLDER, os.path.join(usb, "log"), usb)

        last = time.time()
