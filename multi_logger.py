#!/usr/bin/env python3
# multi_logger.py
#
# Python conversion of multi_logger.c with modifications for network-based RTK.
# Logs are now rotated hourly.
# Log path changed to /mnt/ssd/logs/
#
import sys
import os
import time
import datetime
import threading
import subprocess
import socket
import select
import array
import math
from pathlib import Path

# --- Dependencies Warning ---
# This script requires:
# 1. pyserial: pip install pyserial
# 2. pyalsaaudio: pip install pyalsaaudio OR sudo apt-get install python3-alsaaudio
#
try:
    import serial
    import serial.tools.list_ports
except ImportError:
    print("Error: 'pyserial' library not found. Please run: pip install pyserial", file=sys.stderr)
    sys.exit(1)

try:
    import alsaaudio
except ImportError:
    print("Error: 'pyalsaaudio' library not found. Please run: pip install pyalsaaudio (or sudo apt-get install python3-alsaaudio)", file=sys.stderr)
    sys.exit(1)


# --- Constants ---

# Log Base Directory (Changed per request)
LOG_BASE_DIR = "/mnt/ssd/log"

# RTK Network Source
RTK_HOST = "192.168.5.1"
RTK_PORT = 30719

# ALSA / LTC
PCM_DEVICE = "default"
SAMPLE_RATE = 48000
CHANNELS = 1
VOLUME = 0.80
BITS_PER_FRAME = 80

# Serial Scan
MAX_PORTS = 10  # Max /dev/ttyUSB index to check
SEARCH_TIMEOUT_SEC = 5
SENSOR_MATCH_KEY = b"+TRIG="  # Use bytes for serial data

# --- Global State ---
sensor_port = ""
rtk_source = f"{RTK_HOST}:{RTK_PORT}"

# Status flags
sen_active = False
rtk_active = False
ltc_active = False

# Status counters
sen_count = 0
rtk_count = 0
count_lock = threading.Lock()

# Time synchronization
time_sync_condition = threading.Condition()
time_synced = False


# --- 🎧 LTC Audio Generation ---

class Timecode:
    """Class to hold and calculate timecode values."""
    def __init__(self, fps=30, h=0, m=0, s=0, f=0):
        self.h = h
        self.m = m
        self.s = s
        self.f = f
        self.fps = fps
        self.total = ((h * 3600 + m * 60 + s) * fps) + f

    def update_from_total(self):
        """Recalculate h, m, s, f from total frames."""
        N = self.total
        fps = self.fps
        self.h = (N // (fps * 3600)) % 24
        self.m = (N // (fps * 60)) % 60
        self.s = (N // fps) % 60
        self.f = N % fps

def make_ltc_bits(tc: Timecode) -> list[bool]:
    """Generate the 80-bit LTC frame array."""
    bits = [False] * 80

    fu, ft = tc.f % 10, tc.f // 10
    su, st = tc.s % 10, tc.s // 10
    mu, mt = tc.m % 10, tc.m // 10
    hu, ht = tc.h % 10, tc.h // 10

    for i in range(4): bits[i] = (fu >> i) & 1
    bits[8] = ft & 1; bits[9] = (ft >> 1) & 1

    for i in range(4): bits[16+i] = (su >> i) & 1
    for i in range(3): bits[24+i] = (st >> i) & 1

    for i in range(4): bits[32+i] = (mu >> i) & 1
    for i in range(3): bits[40+i] = (mt >> i) & 1

    for i in range(4): bits[48+i] = (hu >> i) & 1
    for i in range(2): bits[56+i] = (ht >> i) & 1

    # Sync word
    sync = [0,0,1,1, 1,1,1,1, 1,1,1,1, 1,1,0,1]
    bits[64:80] = sync
    
    return bits

def manchester_to_audio(bits: list[bool], samples_per_frame: int) -> array.array:
    """Encode 80 bits into an audio buffer using Manchester (biphase) encoding."""
    audio_data = array.array('h', [0] * samples_per_frame)
    idx = 0
    samples_per_bit = samples_per_frame // 80
    half = samples_per_bit // 2
    level = 1
    val = int(VOLUME * 32767)

    for bit in bits:
        if bit:
            # 1 -> two transitions (01 or 10)
            level ^= 1
            val_to_write = val if level else -val
            for _ in range(half):
                if idx < samples_per_frame: audio_data[idx] = val_to_write; idx += 1
            level ^= 1
            val_to_write = val if level else -val
            for _ in range(half):
                if idx < samples_per_frame: audio_data[idx] = val_to_write; idx += 1
        else:
            # 0 -> one transition (00 or 11)
            level ^= 1
            val_to_write = val if level else -val
            for _ in range(samples_per_bit):
                if idx < samples_per_frame: audio_data[idx] = val_to_write; idx += 1

    # Fill any remaining samples (due to rounding)
    while idx < samples_per_frame:
        audio_data[idx] = audio_data[idx-1]
        idx += 1
        
    return audio_data

def open_pcm(period_frames: int):
    """Open and configure the ALSA PCM device."""
    pcm = alsaaudio.PCM(type=alsaaudio.PCM_PLAYBACK, mode=alsaaudio.PCM_NORMAL, device=PCM_DEVICE)
    pcm.setchannels(CHANNELS)
    pcm.setrate(SAMPLE_RATE)
    pcm.setformat(alsaaudio.PCM_FORMAT_S16_LE)
    pcm.setperiodsize(period_frames)
    return pcm

def ltc_thread():
    """LTC audio generation thread."""
    global ltc_active, time_synced

    # Wait until RTK has synced the system time
    with time_sync_condition:
        while not time_synced:
            time_sync_condition.wait()
    
    # Time is synced, start LTC from current time
    now = datetime.datetime.now()
    tc = Timecode(fps=30, h=now.hour, m=now.minute, s=now.second, f=0)
    
    samples_per_frame = SAMPLE_RATE // tc.fps
    
    try:
        pcm = open_pcm(samples_per_frame)
    except alsaaudio.ALSAAudioError as e:
        print(f"[LTC Thread] Error opening PCM device: {e}", file=sys.stderr)
        return

    print(f"[LTC Thread] Started at {tc.h:02d}:{tc.m:02d}:{tc.s:02d}:{tc.f:02d}")
    ltc_active = True

    try:
        while True:
            bits = make_ltc_bits(tc)
            audio_data = manchester_to_audio(bits, samples_per_frame)
            
            try:
                pcm.write(audio_data.tobytes())
            except alsaaudio.ALSAAudioError as e:
                print(f"[LTC Thread] PCM write error (underrun?): {e}", file=sys.stderr)
                time.sleep(0.01) # Avoid busy-loop
                
            tc.total += 1
            tc.update_from_total()

    except KeyboardInterrupt:
        pass
    finally:
        pcm.close()
        print("[LTC Thread] Stopped.")


# --- 📡 RTK Network Logger ---

def rtk_thread_func():
    """Logs RTK data from a network socket."""
    global rtk_active, rtk_count, time_synced, time_sync_condition
    
    print(f"📡 RTK 로깅 시작: {rtk_source}")
    
    # 변경: 파일 경로와 핸들을 루프 바깥에서 초기화
    current_filepath = None
    log_file = None
    
    # Keep last GNGGA values
    elevation, fix_status, sats, hdop = "", "", "", ""
    
    time_was_set = False # Only set time once

    while True:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.connect((RTK_HOST, RTK_PORT))
                s.settimeout(10.0)
                print(f"[RTK Thread] Connected to {rtk_source}")
                # Use makefile for easy line-by-line reading
                f = s.makefile('r', encoding='ascii', errors='ignore')

                for line in f:
                    rtk_active = True
                    with count_lock:
                        rtk_count += 1
                        
                    line = line.strip()
                    if not line.startswith('$'):
                        continue

                    # --- $GNGGA ---
                    if line.startswith("$GNGGA"):
                        try:
                            parts = line.split('*')[0].split(',')
                            if len(parts) > 9:
                                fix_status = parts[6]
                                sats = parts[7]
                                hdop = parts[8]
                                elevation = parts[9]
                        except Exception:
                            pass # Ignore parsing error

                    # --- $GNRMC ---
                    if line.startswith("$GNRMC"):
                        try:
                            parts = line.split('*')[0].split(',')
                            if len(parts) < 10:
                                continue

                            # Check for valid fix ("A")
                            if parts[2] != 'A' or len(parts[1]) < 6 or len(parts[9]) < 6:
                                continue
                            
                            time6 = parts[1][:6] # HHMMSS
                            date6 = parts[9]     # DDMMYY
                            
                            lat = parts[3]
                            lon = parts[5]
                            speed = parts[7]
                            direction = parts[8]

                            # --- System Time Sync ---
                            if not time_was_set:
                                try:
                                    datetime_str = f"20{date6[4:6]}-{date6[2:4]}-{date6[0:2]} {time6[0:2]}:{time6[2:4]}:{time6[4:6]}"
                                    print(f"[RTK Thread] Received valid time. Setting system clock to: {datetime_str} UTC")
                                    # This requires 'sudo' or passwordless sudo for 'date'
                                    subprocess.run(["date", "-s", datetime_str], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                                    print("[RTK Thread] System time sync complete.")
                                    
                                    # Notify other threads (LTC)
                                    with time_sync_condition:
                                        time_synced = True
                                        time_sync_condition.notify_all()
                                    time_was_set = True
                                    
                                except Exception as e:
                                    print(f"[RTK Thread] ⚠️  Failed to set system time. Run script with sudo.")
                                    print(f"    Error: {e}", file=sys.stderr)
                                    # Still notify, so LTC can start (with potentially wrong time)
                                    if not time_synced:
                                        with time_sync_condition:
                                            time_synced = True # Mark as "done", even if failed
                                            time_sync_condition.notify_all()
                                

                            # --- File Logging (Hourly) ---
                            # 1. 현재 메시지 기준의 파일 경로 생성
                            current_hour = time6[0:2] # HH
                            current_date = f"{date6[4:6]}{date6[2:4]}{date6[0:2]}" # YYMMDD
                            
                            # [변경됨] 로그 기본 경로를 LOG_BASE_DIR 사용
                            dir_path_str = f"{LOG_BASE_DIR}/{current_date}"
                            file_name_str = f"rtk_{current_hour}.csv" # 예: rtk_14.csv
                            
                            new_filepath = Path(dir_path_str) / file_name_str

                            # 2. 파일 경로가 변경되었는지 확인 (시간 또는 날짜 변경)
                            if new_filepath != current_filepath:
                                if log_file:
                                    log_file.close()
                                
                                # 디렉토리 생성
                                Path(dir_path_str).mkdir(parents=True, exist_ok=True)
                                
                                # 새 파일인지 확인하여 헤더 추가
                                file_exists = new_filepath.exists()
                                
                                log_file = open(new_filepath, "a")
                                if not file_exists:
                                    log_file.write("date,time,latitude,longitude,elevation,fix_status,satellite_count,hdop,direction,speed\n")
                                
                                current_filepath = new_filepath # 현재 파일 경로 업데이트
                            
                            # 3. 파일에 쓰기
                            if log_file:
                                log_file.write(f"{date6},{time6},{lat},{lon},{elevation},{fix_status},{sats},{hdop},{direction},{speed}\n")
                                log_file.flush()

                        except Exception as e:
                            print(f"[RTK Thread] NMEA parse error: {e}\n    Line: {line}", file=sys.stderr)

        except socket.timeout:
            print(f"[RTK Thread] Socket timed out. Reconnecting...", file=sys.stderr)
        except socket.error as e:
            print(f"[RTK Thread] Socket error: {e}. Reconnecting in 5s...", file=sys.stderr)
        except KeyboardInterrupt:
            break
        except Exception as e:
            print(f"[RTK Thread] Unexpected error: {e}. Reconnecting in 5s...", file=sys.stderr)
        
        # 변경: 연결이 끊기면 파일 핸들 초기화
        rtk_active = False
        if log_file:
            log_file.close()
            log_file = None
        current_filepath = None # 재연결 시 파일 경로를 다시 확인하도록 함
        time.sleep(5) # Wait before reconnecting


# --- 📟 Sensor Serial Logger ---

def get_sensor_log_path():
    """Generates the directory and file path for sensor logs (hourly)."""
    now = datetime.datetime.now()
    # [변경됨] 로그 기본 경로를 LOG_BASE_DIR 사용
    dir_path_str = now.strftime(f"{LOG_BASE_DIR}/%y%m%d")
    dir_path = Path(dir_path_str)
    
    # 변경: 파일명에 시간을 추가 (예: sen_14.csv)
    file_name = now.strftime("sen_%H.csv")
    file_path = dir_path / file_name
    return dir_path, file_path

def sensor_thread_func():
    """Logs data from the identified sensor serial port."""
    global sen_active, sen_count
    
    if not sensor_port:
        print("sensor port empty", file=sys.stderr)
        return

    try:
        ser = serial.Serial(sensor_port, 115200, timeout=1)
    except serial.SerialException as e:
        print(f"open sensor {sensor_port} failed: {e}", file=sys.stderr)
        return

    print(f"✅ 센서 로깅 시작: {sensor_port}")
    
    prev_file_path = None
    fp = None

    try:
        while True:
            try:
                # Read whatever is available
                data = ser.read(ser.in_waiting or 1)
                if data:
                    sen_active = True
                    with count_lock:
                        sen_count += 1
                    
                    data_str = data.decode('ascii', errors='ignore').strip()
                    if not data_str:
                        continue

                    # Get current log path
                    dir_path, file_path = get_sensor_log_path()

                    # Check for date/hour rollover
                    if file_path != prev_file_path:
                        if fp:
                            fp.close()
                        
                        dir_path.mkdir(parents=True, exist_ok=True)
                        
                        # 변경: 새 파일인지 확인하여 헤더 추가
                        file_exists = file_path.exists()
                        
                        fp = open(file_path, "a")
                        
                        if not file_exists:
                            fp.write("time,sensor_data\n") # 헤더 추가
                        
                        prev_file_path = file_path
                    
                    # Get high-resolution timestamp
                    now = datetime.datetime.now()
                    timestamp = now.strftime("%H:%M:%S") + f":{now.microsecond//1000:03d}"
                    
                    # Write to file
                    fp.write(f"{timestamp}, {data_str}\n")
                    fp.flush()

                else:
                    # No data, short sleep
                    time.sleep(0.01)

            except serial.SerialException as e:
                print(f"[Sensor Thread] Serial error: {e}. Reconnecting...", file=sys.stderr)
                if fp: fp.close()
                ser.close()
                time.sleep(5)
                try:
                    ser.open()
                except Exception as open_e:
                    print(f"[Sensor Thread] Failed to reopen serial port: {open_e}", file=sys.stderr)
                    time.sleep(5) # Wait before trying again
                prev_file_path = None # Force file reopen
            
    except KeyboardInterrupt:
        pass
    finally:
        if fp:
            fp.close()
        ser.close()
        print("[Sensor Thread] Stopped.")


# --- 🖥️ Port Scanning & Monitor ---

def is_mostly_binary(ser):
    """Check if data from serial port is mostly binary."""
    total, ascii_count = 0, 0
    start = time.time()
    try:
        while time.time() - start < 2:
            r, _, _ = select.select([ser], [], [], 1.0)
            if r:
                buf = ser.read(256)
                if not buf:
                    continue
                for byte in buf:
                    if 32 <= byte <= 126 or byte in (10, 13): # ASCII printable + \n \r
                        ascii_count += 1
                    total += 1
    except Exception:
        pass
    
    if total == 0: return False # No data, assume not binary
    ratio = (ascii_count / total) * 100.0
    return ratio < 70.0 # Less than 70% ASCII is "binary-ish"

def is_sensor_port(ser):
    """Check if the sensor magic string is on this port."""
    line_buf = b""
    start = time.time()
    try:
        while time.time() - start < SEARCH_TIMEOUT_SEC:
            r, _, _ = select.select([ser], [], [], 1.0)
            if r:
                buf = ser.read(256)
                if not buf:
                    continue
                for byte in buf:
                    if byte in (10, 13): # \n or \r
                        if line_buf:
                            #print(f"[CHECK SENSOR] {line_buf}")
                            if SENSOR_MATCH_KEY in line_buf:
                                return True
                            line_buf = b""
                    elif 32 <= byte <= 126: # Build line from printable
                        line_buf += bytes([byte])
                        if len(line_buf) > 1024:
                            line_buf = b"" # Avoid overflow
            else:
                # select timeout
                pass
    except Exception:
        pass
    return False

def port_check_worker(port_name):
    """Thread worker to check a single serial port."""
    global sensor_port
    
    if sensor_port: # Stop if we already found it
        return
        
    try:
        with serial.Serial(port_name, 115200, timeout=0.1) as ser:
            time.sleep(0.5) # Give port time to settle
            if is_mostly_binary(ser):
                # Binary-ish -> candidate sensor
                # Re-open in blocking mode for line check
                ser.timeout = 1.0
                if is_sensor_port(ser):
                    print(f"[Port Scan] Found Sensor at {port_name}")
                    if not sensor_port: # Thread-safe-ish check
                        sensor_port = port_name
    except serial.SerialException:
        pass # Port is busy or doesn't exist
    except Exception as e:
        print(f"[Port Scan] Error checking {port_name}: {e}", file=sys.stderr)


def monitor_thread_func():
    """Prints the status of all logger threads."""
    # ✅ BUG FIX: 'global' now includes all flags
    global sen_count, rtk_count, sen_active, rtk_active, ltc_active
    while True:
        try:
            with count_lock:
                s_count, r_count = sen_count, rtk_count
                sen_count, rtk_count = 0, 0 # Reset counters
            
            s_stat = f"{'●' if sen_active else '○'}sen"
            r_stat = f"{'●' if rtk_active else '○'}rtk"
            l_stat = f"{'●' if ltc_active else '○'}ltc"
            
            print(f"\r{s_stat}: {s_count*2:<3} |  {r_stat}: {r_count*2:<3} |  {l_stat}      ", end="", flush=True)
            
            # Reset one-shot active flags for next cycle
            sen_active = False
            rtk_active = False
            
            time.sleep(0.5)
        except KeyboardInterrupt:
            break
        except Exception as e:
            # 버그 발생 시 모니터 스레드가 죽지 않도록 방지
            print(f"[Monitor Error] {e}", file=sys.stderr)
            time.sleep(1)

# --- Main Execution ---

def main():
    # --- Check Log Directory ---
    if not os.path.exists("/mnt/ssd"):
        print("⚠️  Warning: /mnt/ssd does not exist! Logs might fail to write.", file=sys.stderr)
    else:
        print(f"📂 Log Directory: {LOG_BASE_DIR}")

    # --- 1. Scan for Sensor Port ---
    print("🔍 스캐닝 /dev/ttyUSB* 포트...")
    # We only scan for the sensor. RTK is now fixed.
    ports_to_check = [f"/dev/ttyUSB{i}" for i in range(MAX_PORTS)]
    check_threads = []
    
    for port in ports_to_check:
        t = threading.Thread(target=port_check_worker, args=(port,), daemon=True)
        t.start()
        check_threads.append(t)
        
    for t in check_threads:
        t.join()
        
    if not sensor_port:
        print("⚠️ 센서 포트를 찾지 못했습니다. (RTK는 네트워크로 계속 진행)")
    
    print("---")
    print(f"탐지 결과 -> RTK: {rtk_source} (Network)")
    print(f"탐지 결과 -> SENSOR: {sensor_port or '(없음)'}")
    print("---")

    # --- 2. Start All Threads ---
    threads = []
    
    # Monitor Thread
    monitor_t = threading.Thread(target=monitor_thread_func, daemon=True)
    threads.append(monitor_t)

    # Sensor Thread
    if sensor_port:
        sensor_t = threading.Thread(target=sensor_thread_func, daemon=True)
        threads.append(sensor_t)

    # RTK Thread
    rtk_t = threading.Thread(target=rtk_thread_func, daemon=True)
    threads.append(rtk_t)
    
    # LTC Thread
    ltc_t = threading.Thread(target=ltc_thread, daemon=True)
    threads.append(ltc_t)
    
    # Start all
    for t in threads:
        t.start()
        
    # --- 3. Wait for interruption ---
    try:
        # Keep main thread alive
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nShutting down...")

if __name__ == "__main__":
    main()
