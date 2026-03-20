#!/usr/bin/env python3
import os
import time
import shutil
import threading
from datetime import datetime
import gi
import subprocess
import math

gi.require_version('Gst', '1.0')
from gi.repository import Gst, GLib

# GStreamer initialization
Gst.init(None)

# --- Settings ---
RTSP_URL = r"rtsp://admin:Hu924688@192.168.10.64:554/Streaming/Channels/101"
MAX_RETRIES = 10            # Maximum retry attempts (0 = infinite)
RETRY_INTERVAL = 5          # Retry wait time (seconds)
SEGMENT_DURATION = 60 * 0.5   # Segment duration in seconds (e.g., 1 minute)

# Disk cleanup threshold
DISK_CLEANUP_THRESHOLD_GB = 0.3
CHECK_INTERVAL_SECONDS = 10 * 60  # Check every 10 minutes
LOG_RETENTION_DAYS = 10  # 로그 보관일 (폴더 단위 삭제)

# Base directories on SSD
VIDEO_DIR = "/mnt/ssd/video"
LOG_DIR = "/mnt/ssd/log"

# Ensure base video and log directory exist
def make_folder_if_not_exist(p):
    try:
        os.makedirs(p, exist_ok=True)
    except Exception:
        pass

make_folder_if_not_exist(VIDEO_DIR)
make_folder_if_not_exist(LOG_DIR)

def get_log_fp():
    """Return log file handle (UTF-8)."""
    now = datetime.now()
    folder = os.path.join(LOG_DIR, now.strftime('%Y%m%d'))
    make_folder_if_not_exist(folder)
    return open(os.path.join(folder, f"system_{now.strftime('%Y%m%d_%H')}.log"), "a", buffering=1, encoding="utf-8")

def log_write(msg, log_fp):
    """Write message to log file and console."""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        log_fp.write(f"[{ts}] {msg}\n")
        log_fp.flush()
    except Exception as e:
        print(f"Failed to write to log file: {e}")
    print(f"[{ts}] {msg}")

class RTSPRecorderThread(threading.Thread):
    """GStreamer pipeline management thread using splitmuxsink for safe segmentation."""
    def __init__(self, log_file_handle):
        super().__init__()
        self.pipeline = None
        self.loop = None
        self.stop_event = threading.Event()
        self.log_fp = log_file_handle
        self.retries = 0

    def build_pipeline(self, segment_duration_s):
        max_size_time_ns = int(segment_duration_s * 1e9)
        pipeline_str = (
            f'rtspsrc location="{RTSP_URL}" latency=200 protocols=tcp name=rtsp_src '
            f'rtsp_src. ! application/x-rtp,media=video,encoding-name=H264 ! '
            f'rtpjitterbuffer ! rtph264depay ! h264parse ! queue ! '
            f'splitmuxsink name=splitmux muxer=mp4mux max-size-time={max_size_time_ns}'
        )
        pipeline = Gst.parse_launch(pipeline_str)
        splitmux = pipeline.get_by_name("splitmux")
        splitmux.connect("format-location", self.on_format_location)
        return pipeline

    def on_format_location(self, splitmux, fragment_id):
        """콜백: 새로운 세그먼트가 시작될 때 호출되어 파일명 생성."""
        now = datetime.now()
        day_dir = now.strftime("%Y%m%d")
        hour_dir = now.strftime("%H")
        folder = os.path.join(VIDEO_DIR, day_dir, hour_dir)
        os.makedirs(folder, exist_ok=True)

        filename = now.strftime(f"{day_dir}_{hour_dir}%M%S_deepx.mp4")
        full_path = os.path.join(folder, filename)

        log_write(f"New segment: {full_path}", self.log_fp)
        return full_path

    def bus_message(self, bus, message):
        t = message.type
        if t == Gst.MessageType.EOS:
            log_write("Stream ended (EOS).", self.log_fp)
            if self.loop and self.loop.is_running():
                self.loop.quit()
        elif t == Gst.MessageType.ERROR:
            err, debug = message.parse_error()
            try:
                err_msg = err.message
            except Exception:
                err_msg = str(err)
            log_write(f"GStreamer ERROR: {err_msg} DEBUG: {debug}", self.log_fp)
            if self.loop and self.loop.is_running():
                self.loop.quit()
        return True

    def ensure_folder_structure(self):
        """Create today's date + hour folder if missing and return that path."""
        now = datetime.now()
        day_dir = now.strftime("%Y%m%d")
        hour_dir = now.strftime("%H")
        path = os.path.join(VIDEO_DIR, day_dir, hour_dir)
        try:
            os.makedirs(path, exist_ok=True)
            log_write(f"Ensured directory for recording: {path}", self.log_fp)
        except Exception as e:
            log_write(f"Failed to create directory {path}: {e}", self.log_fp)
        return path

    def start_pipeline(self):
        folder = self.ensure_folder_structure()
        now = datetime.now()
        base_name = now.strftime("%Y%m%d_%H%M%S_deepx")
        filename_template = os.path.join(folder, f"{base_name}_%05d.mp4")

        try:
            self.pipeline = self.build_pipeline(SEGMENT_DURATION)
        except Exception as e:
            log_write(f"Failed to build pipeline: {e}", self.log_fp)
            return False

        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self.bus_message)

        rc = self.pipeline.set_state(Gst.State.PLAYING)
        if rc == Gst.StateChangeReturn.FAILURE:
            log_write("Failed to set pipeline to PLAYING.", self.log_fp)
            try:
                bus.remove_signal_watch()
            except Exception:
                pass
            return False

        log_write(f"Pipeline set to PLAYING. Writing to: {filename_template}", self.log_fp)
        return True

    def stop_pipeline(self):
        try:
            if self.pipeline:
                try:
                    self.pipeline.send_event(Gst.Event.new_eos())
                except Exception:
                    pass
                self.pipeline.set_state(Gst.State.NULL)
                bus = self.pipeline.get_bus()
                try:
                    bus.remove_signal_watch()
                except Exception:
                    pass
                del self.pipeline
                self.pipeline = None
                log_write("Pipeline stopped and resources released.", self.log_fp)
        except Exception as e:
            log_write(f"Error while stopping pipeline: {e}", self.log_fp)

    def run(self):
        self.loop = GLib.MainLoop()
        while not self.stop_event.is_set():
            started = self.start_pipeline()
            if not started:
                self.retries += 1
                if MAX_RETRIES and self.retries >= MAX_RETRIES:
                    log_write("Maximum retries reached. Exiting recorder thread.", self.log_fp)
                    break
                log_write(f"Retrying to start pipeline in {RETRY_INTERVAL} seconds... (attempt {self.retries})", self.log_fp)
                time.sleep(RETRY_INTERVAL)
                continue

            self.retries = 0
            try:
                log_write("Recording running (splitmuxsink handling file segmentation).", self.log_fp)
                self.loop.run()
            except Exception as e:
                log_write(f"MainLoop exception: {e}", self.log_fp)
            finally:
                self.stop_pipeline()
                if self.stop_event.is_set():
                    break
                log_write(f"Waiting {RETRY_INTERVAL} seconds before attempting restart...", self.log_fp)
                time.sleep(RETRY_INTERVAL)
                self.ensure_folder_structure()

    def stop_recording(self):
        self.stop_event.set()
        try:
            if self.loop and self.loop.is_running():
                self.loop.quit()
        except Exception:
            pass
        self.stop_pipeline()

class CleanerThread(threading.Thread):
    """Thread that periodically checks disk usage and deletes old files when space is low, 
       + log rotation by date."""
    def __init__(self, log_file_handle):
        super().__init__()
        self.stop_event = threading.Event()
        self.log_fp = log_file_handle

    def run(self):
        while not self.stop_event.is_set():
            log_write("🔄 Checking disk space and cleanup status...", self.log_fp)

            # 1) 디스크 용량 기반 자동 삭제
            self.clean_old_files_if_needed()

            # 2) 날짜 기준 로그 자동 삭제
            self.delete_old_log_folders()

            log_write(f"✅ Check complete. Waiting {CHECK_INTERVAL_SECONDS} seconds for next cycle.", self.log_fp)
            self.stop_event.wait(CHECK_INTERVAL_SECONDS)

        log_write("Cleaner thread stopped.", self.log_fp)

    # -------------------------------------------------------------
    # --- Log Rotation Section: 날짜 기준 오래된 로그 삭제 기능 ---
    # -------------------------------------------------------------
    def delete_old_log_folders(self):
        """Delete log folders older than LOG_RETENTION_DAYS."""
        try:
            now = datetime.now()
            cutoff_date = now - timedelta(days=LOG_RETENTION_DAYS)
            cutoff_str = cutoff_date.strftime("%Y%m%d")

            log_write(f"🧹 Log rotation: deleting folders older than {cutoff_str}", self.log_fp)

            if not os.path.exists(LOG_DIR):
                return

            for folder_name in os.listdir(LOG_DIR):
                folder_path = os.path.join(LOG_DIR, folder_name)

                # YYYYMMDD 형식 폴더인지 확인
                if not folder_name.isdigit() or len(folder_name) != 8:
                    continue

                # 오래된 폴더인지 판단
                if folder_name < cutoff_str:
                    try:
                        shutil.rmtree(folder_path)
                        log_write(f"🗑️ Deleted old log folder: {folder_path}", self.log_fp)
                    except Exception as e:
                        log_write(f"⚠️ Failed to delete log folder {folder_path}: {e}", self.log_fp)

        except Exception as e:
            log_write(f"🚨 Log rotation error: {e}", self.log_fp)

    # -------------------------------------------------------------
    # --- 이하 기존 디스크 정리 코드 (변경 없음) ---
    # -------------------------------------------------------------

    def clean_old_files_if_needed(self):
        try:
            path = "/mnt/ssd"
            total, used, free = shutil.disk_usage(path)
            free_gb = free / (1024 ** 3)
            log_msg = (f"💾 Disk Usage: Total={total/(1024**3):.2f}GB, "
                       f"Used={used/(1024**3):.2f}GB, Free={free_gb:.2f}GB")
            log_write(log_msg, self.log_fp)

            if free_gb < DISK_CLEANUP_THRESHOLD_GB:
                log_write(f"⚠️ Low disk space ({free_gb:.2f}GB). Starting cleanup...", self.log_fp)
                files_to_clean = self.get_all_files_sorted_by_time([VIDEO_DIR, LOG_DIR])
                if not files_to_clean:
                    log_write("No files found for deletion.", self.log_fp)
                    return

                current_free_gb = free_gb
                while current_free_gb < DISK_CLEANUP_THRESHOLD_GB:
                    if not files_to_clean:
                        log_write("All files deleted, but still not enough space.", self.log_fp)
                        break
                    oldest_file_path = files_to_clean.pop(0)
                    try:
                        file_size = os.path.getsize(oldest_file_path)
                        os.remove(oldest_file_path)
                        log_write(f"🗑️ Deleted old file: {oldest_file_path}", self.log_fp)
                        current_free_gb += file_size / (1024 ** 3)
                    except FileNotFoundError:
                        pass
                    except Exception as e:
                        log_write(f"Error deleting file {oldest_file_path}: {e}", self.log_fp)

                log_write("Cleanup process completed.", self.log_fp)
                self.clean_empty_folders([VIDEO_DIR, LOG_DIR])
            else:
                log_write("✅ Disk space is sufficient.", self.log_fp)

        except Exception as e:
            log_write(f"🚨 Critical error during disk cleanup: {e}", self.log_fp)

    def get_all_files_sorted_by_time(self, root_dirs):
        all_files = []
        for root_dir in root_dirs:
            if not os.path.exists(root_dir):
                continue
            for dirpath, _, filenames in os.walk(root_dir):
                for filename in filenames:
                    file_path = os.path.join(dirpath, filename)
                    try:
                        creation_time = os.path.getctime(file_path)
                        all_files.append((creation_time, file_path))
                    except FileNotFoundError:
                        continue
        all_files.sort(key=lambda x: x[0])
        return [file[1] for file in all_files]

    def clean_empty_folders(self, root_dirs):
        log_write("Cleaning up empty folders...", self.log_fp)
        for root_dir in root_dirs:
            if not os.path.exists(root_dir):
                continue
            for dirpath, _, _ in os.walk(root_dir, topdown=False):
                try:
                    if not os.listdir(dirpath):
                        os.rmdir(dirpath)
                        log_write(f"📁 Deleted empty folder: {dirpath}", self.log_fp)
                except OSError as e:
                    log_write(f"⚠️ Error deleting folder {dirpath}: {e}", self.log_fp)

    def stop(self):
        self.stop_event.set()

if __name__ == "__main__":
    main_log_fp = get_log_fp()
    log_write("Program started.", main_log_fp)

    recorder_thread = RTSPRecorderThread(log_file_handle=main_log_fp)
    recorder_thread.start()

    cleaner_thread = CleanerThread(log_file_handle=main_log_fp)
    cleaner_thread.start()

    try:
        recorder_thread.join()
    except KeyboardInterrupt:
        log_write("KeyboardInterrupt detected. Stopping program...", main_log_fp)
    finally:
        recorder_thread.stop_recording()
        cleaner_thread.stop()
        recorder_thread.join()
        cleaner_thread.join()
        log_write("Program terminated.", main_log_fp)
        main_log_fp.close()
