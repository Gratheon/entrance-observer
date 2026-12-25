import os
import time
import datetime
import atexit
import cv2
import gc
import platform
import json
import glob
import shutil
import subprocess
import signal
from urllib.parse import quote
from flask import Flask, Response, render_template_string, jsonify, request, abort, send_file, send_from_directory
import threading
import logging
from ultralytics import YOLO
from collections import deque, defaultdict
import queue
import numpy as np
from scipy.spatial.distance import pdist, squareform

from src.cameras import list_available_cameras, get_default_camera_config, initialize_camera
from src.video_utils import VideoWriterFactory
from app_settings import (
    DEFAULT_CAMERA_PROPERTIES,
    DEFAULT_DETECTION_RECTANGLE,
    DEFAULT_STORAGE_SETTINGS,
    get_night_mode_settings,
    get_telemetry_settings,
    get_video_settings,
    get_storage_settings,
    has_effective_api_token,
    load_raw_settings,
    merge_settings,
    save_settings_file,
)
from uploader import (
    upload_file_async,
    delete_old_mp4_files,
    start_live_command_loop,
)
import storage_manager
from counter import count_bees_from_frames_async
from pose import HeadContactTracker, PoseEstimator, draw_poses

app = Flask(__name__)
video_frame = None
yolo_frame = None
frame_lock = threading.Lock()
bee_counts_history = deque(maxlen=5000)  # Keep 24h even with 20-second detection chunks (4320 rows).
bee_counts_history_lock = threading.Lock()
BEE_COUNTS_HISTORY_HOURS = 24
BEE_COUNTS_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
capture_thread_running = False
camera_properties = DEFAULT_CAMERA_PROPERTIES.copy()
camera_lock = threading.Lock()
camera_instance = None
detection_line_coefficient = 0.5
counting_mode = 'line'
detection_rectangle = DEFAULT_DETECTION_RECTANGLE.copy()
entrance_position = 'bottom'
track_history = defaultdict(list)
VIDEO_FILE_EXTENSIONS = {'.mp4', '.mov', '.m4v', '.webm', '.avi', '.mkv'}
CAMERA_RETRY_INTERVAL_SECONDS = 10
CAMERA_READ_FAILURE_TIMEOUT_SECONDS = 5
CAMERA_STATUS_PLACEHOLDER_WIDTH = 960
CAMERA_STATUS_PLACEHOLDER_HEIGHT = 540
shutdown_requested = threading.Event()
accelerator_cleanup_lock = threading.Lock()
camera_status_lock = threading.Lock()
camera_status = {
    "state": "starting",
    "message": "Camera is starting...",
    "detail": "Waiting for the observer worker to initialize camera capture.",
    "updated_at": datetime.datetime.utcnow().isoformat() + "Z",
}


weights_path = os.path.abspath(os.path.join(os.path.dirname(__file__),'..','weights', 'best.pt'))
logging.getLogger('ultralytics').setLevel(logging.WARNING)
model = YOLO(weights_path)
pose_estimator = PoseEstimator()


def request_shutdown():
    global capture_thread_running
    shutdown_requested.set()
    capture_thread_running = False


def release_accelerator_memory():
    global model
    with accelerator_cleanup_lock:
        try:
            if model is not None:
                predictor = getattr(model, "predictor", None)
                if predictor is not None:
                    predictor.model = None

                backend_model = getattr(model, "model", None)
                if backend_model is not None and hasattr(backend_model, "cpu"):
                    try:
                        backend_model.cpu()
                    except Exception as exc:
                        print(f"Failed to move YOLO model to CPU during cleanup: {exc}")

                model = None
        except Exception as exc:
            print(f"Failed to release YOLO model during cleanup: {exc}")

        gc.collect()

        try:
            import torch
        except Exception as exc:
            print(f"PyTorch unavailable during CUDA cleanup: {exc}")
            return

        try:
            cuda_available = torch.cuda.is_available()
        except Exception as exc:
            print(f"Failed to check CUDA availability during cleanup: {exc}")
            cuda_available = False

        if not cuda_available:
            return

        for action_name, action in (
            ("synchronize", torch.cuda.synchronize),
            ("empty_cache", torch.cuda.empty_cache),
            ("ipc_collect", getattr(torch.cuda, "ipc_collect", None)),
        ):
            if action is None:
                continue
            try:
                action()
            except Exception as exc:
                print(f"CUDA cleanup step {action_name} failed: {exc}")


def cleanup_observer_runtime(camera=None):
    global camera_instance
    active_camera = camera

    with camera_lock:
        if active_camera is None:
            active_camera = camera_instance
        if active_camera is camera_instance:
            camera_instance = None

    if active_camera is not None:
        try:
            active_camera.release()
        except Exception as exc:
            print(f"Failed to release camera during cleanup: {exc}")

    try:
        cv2.destroyAllWindows()
    except Exception as exc:
        if "The function is not implemented" not in str(exc):
            print(f"Failed to destroy OpenCV windows during cleanup: {exc}")

    release_accelerator_memory()


def handle_shutdown_signal(signum, _frame):
    print(f"Received signal {signum}; shutting down observer.")
    request_shutdown()
    raise SystemExit(0)


def normalize_detection_rectangle(rectangle):
    """Clamp rectangle coefficients so stored UI geometry always fits inside the video frame."""
    min_size = 0.03
    rectangle = rectangle or {}
    x = float(rectangle.get("x", detection_rectangle["x"]))
    y = float(rectangle.get("y", detection_rectangle["y"]))
    width = float(rectangle.get("width", detection_rectangle["width"]))
    height = float(rectangle.get("height", detection_rectangle["height"]))

    width = min(max(width, min_size), 1.0)
    height = min(max(height, min_size), 1.0)
    x = min(max(x, 0.0), 1.0 - width)
    y = min(max(y, 0.0), 1.0 - height)

    return {
        "x": x,
        "y": y,
        "width": width,
        "height": height,
    }


def is_day_time():
    """Checks if the current time is within the configured processing hours."""
    night_mode = get_night_mode_settings()
    if not night_mode.get("enabled", True):
        return True

    day_start_hour = int(night_mode.get("day_start_hour", 6))
    day_end_hour = int(night_mode.get("day_end_hour", 22))

    if day_start_hour == day_end_hour:
        return True

    current_hour = datetime.datetime.now().hour
    if day_start_hour < day_end_hour:
        return day_start_hour <= current_hour < day_end_hour

    # Supports schedules crossing midnight, e.g. active from 22:00 to 06:00.
    return current_hour >= day_start_hour or current_hour < day_end_hour


def draw_detection_rectangles(frame, boxes):
    """Draw only bee bounding rectangles so the preview stays readable during dense traffic."""
    annotated_frame = frame.copy()
    if boxes is None or len(boxes.xyxy) == 0:
        return annotated_frame

    for box in boxes.xyxy.cpu().tolist():
        x1, y1, x2, y2 = [int(value) for value in box]
        cv2.rectangle(annotated_frame, (x1, y1), (x2, y2), (255, 0, 0), 3)

    return annotated_frame


def set_camera_status(state, message, detail=None):
    """Store camera health so the MJPEG preview and UI can explain hardware failures."""
    with camera_status_lock:
        camera_status.update({
            "state": state,
            "message": message,
            "detail": detail or "",
            "updated_at": datetime.datetime.utcnow().isoformat() + "Z",
        })


def get_camera_status():
    with camera_status_lock:
        return camera_status.copy()


def get_live_control_status():
    status = get_camera_status()
    return {
        "cameraStatus": status.get("state") or "unknown",
        "publisherState": "active" if capture_thread_running else "idle",
        "status": {
            "cameraMessage": status.get("message"),
            "cameraDetail": status.get("detail"),
            "captureThreadRunning": capture_thread_running,
            "liveRelayProtocol": "http-jpeg-push",
            "livePlaybackProtocol": "multipart/x-mixed-replace",
            "liveFrameContentType": "image/jpeg",
        },
    }


def draw_centered_text(frame, lines, color=(255, 255, 255), line_height=34):
    """Draw readable centered text on generated status frames without needing templates."""
    font = cv2.FONT_HERSHEY_SIMPLEX
    y = (frame.shape[0] - (len(lines) - 1) * line_height) // 2
    for line in lines:
        text_size = cv2.getTextSize(line, font, 0.78, 2)[0]
        x = max(20, (frame.shape[1] - text_size[0]) // 2)
        cv2.putText(frame, line, (x, y), font, 0.78, color, 2, cv2.LINE_AA)
        y += line_height


def create_camera_status_frame(width=CAMERA_STATUS_PLACEHOLDER_WIDTH, height=CAMERA_STATUS_PLACEHOLDER_HEIGHT):
    status = get_camera_status()
    frame = np.zeros((height, width, 3), dtype=np.uint8)
    frame[:] = (30, 30, 30)

    state = status.get("state", "unknown")
    is_error = state in {"missing", "read_error", "error"}
    accent = (55, 93, 245) if is_error else (40, 160, 90)
    cv2.rectangle(frame, (0, 0), (width, 72), accent, -1)
    cv2.putText(frame, "Entrance Observer", (28, 46), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (255, 255, 255), 2, cv2.LINE_AA)

    title = status.get("message") or "Camera preview unavailable"
    detail = status.get("detail") or "Check camera connection and service logs."
    updated_at = status.get("updated_at", "")
    lines = [title, detail]
    if updated_at:
        lines.append(f"Last update: {updated_at}")
    draw_centered_text(frame, lines, color=(245, 245, 245))
    return frame


def put_camera_status_overlay(frame, message, detail=None):
    """Overlay transient status on a real camera frame while keeping calibration guides visible."""
    overlay = frame.copy()
    cv2.rectangle(overlay, (0, 0), (frame.shape[1], 56), (0, 0, 0), -1)
    cv2.addWeighted(overlay, 0.55, frame, 0.45, 0, frame)
    cv2.putText(frame, message, (18, 36), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 230, 255), 2, cv2.LINE_AA)
    if detail:
        cv2.putText(frame, detail, (18, 82), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (220, 220, 220), 1, cv2.LINE_AA)
    return frame


def get_track_color(track_id):
    """Return a stable BGR color so a bee trail keeps the same color between frames."""
    numeric_id = int(track_id)
    hashed_id = numeric_id * 2654435761
    return (
        hashed_id & 0xFF,
        (hashed_id >> 8) & 0xFF,
        (hashed_id >> 16) & 0xFF,
    )


def draw_tracking_trail(frame, track, track_id):
    """Draw movement trails without reintroducing YOLO labels or confidence text."""
    if len(track) < 2:
        return

    track_np = np.array(track, dtype=np.int32).reshape((-1, 1, 2))
    cv2.polylines(frame, [track_np], isClosed=False, color=get_track_color(track_id), thickness=2)
def get_detection_runtime_settings():
    """Read live AI thresholds per frame so UI changes apply without a server restart."""
    video_settings = get_video_settings()
    return {
        "bee_confidence_threshold": float(video_settings.get("bee_confidence_threshold", 0.5)),
        "bee_max_detections": int(video_settings.get("bee_max_detections", 1000) or 1000),
        "pose_enabled": bool(video_settings.get("pose_enabled", False)),
    }


def parse_telemetry_timestamp(value):
    """Return a UTC-aware datetime for JSONL telemetry timestamps."""
    if not value:
        return None
    try:
        normalized_value = str(value).replace("Z", "+00:00")
        parsed = datetime.datetime.fromisoformat(normalized_value)
    except ValueError:
        return None

    if parsed.tzinfo is None:
        # telemetry.save_telemetry_locally stores datetime.utcnow().isoformat(),
        # so naive timestamps in local JSONL files are UTC values.
        return parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def format_bee_count_time(timestamp_utc):
    """Format UTC JSONL timestamps for the UI in the device's local timezone."""
    return timestamp_utc.astimezone().strftime(BEE_COUNTS_TIME_FORMAT)


def parse_bee_count_display_time(value):
    try:
        return datetime.datetime.strptime(str(value), BEE_COUNTS_TIME_FORMAT)
    except (TypeError, ValueError):
        return None


def is_recent_bee_count(entry, cutoff_local):
    entry_time = parse_bee_count_display_time(entry.get("time"))
    return entry_time is None or entry_time >= cutoff_local


def prune_bee_counts_history_locked(now_local=None):
    """Keep only the configured rolling window in memory while preserving insertion order."""
    now_local = now_local or datetime.datetime.now()
    cutoff_local = now_local - datetime.timedelta(hours=BEE_COUNTS_HISTORY_HOURS)
    recent_entries = [
        entry for entry in bee_counts_history
        if is_recent_bee_count(entry, cutoff_local)
    ]
    bee_counts_history.clear()
    bee_counts_history.extend(recent_entries)


def append_bee_count(metrics_data, now_local=None):
    """Add one metrics row to the UI history and prune rows older than 24h."""
    now_local = now_local or datetime.datetime.now()
    entry = dict(metrics_data or {})
    entry.setdefault("time", now_local.strftime(BEE_COUNTS_TIME_FORMAT))
    with bee_counts_history_lock:
        bee_counts_history.append(entry)
        prune_bee_counts_history_locked(now_local)


def iter_recent_telemetry_metric_entries(telemetry_dir, now_utc=None):
    """Yield metrics rows from local telemetry JSONL files inside the last 24h window."""
    now_utc = now_utc or datetime.datetime.now(datetime.timezone.utc)
    cutoff_utc = now_utc - datetime.timedelta(hours=BEE_COUNTS_HISTORY_HOURS)
    cutoff_local = now_utc.astimezone().replace(tzinfo=None) - datetime.timedelta(hours=BEE_COUNTS_HISTORY_HOURS)
    file_pattern = os.path.join(telemetry_dir, "metrics_*.jsonl")

    for file_path in sorted(glob.glob(file_pattern)):
        try:
            with open(file_path, "r") as metrics_file:
                for line in metrics_file:
                    try:
                        payload = json.loads(line)
                    except json.JSONDecodeError:
                        continue

                    metrics = payload.get("metrics") if isinstance(payload, dict) else None
                    if not isinstance(metrics, dict):
                        continue

                    entry = dict(metrics)
                    timestamp_utc = parse_telemetry_timestamp(payload.get("timestamp"))
                    if timestamp_utc is not None:
                        if timestamp_utc < cutoff_utc:
                            continue
                        entry.setdefault("time", format_bee_count_time(timestamp_utc))
                        yield timestamp_utc, entry
                        continue

                    display_time = parse_bee_count_display_time(entry.get("time"))
                    if display_time is None or display_time < cutoff_local:
                        continue
                    # Local display-only timestamps are older legacy rows. Sort them with
                    # an approximate local timestamp for deterministic charts.
                    yield display_time.astimezone(), entry
        except OSError as error:
            print(f"⚠️ Could not read bee count history from {file_path}: {error}")


def load_recent_bee_counts_history(now_utc=None):
    """Restore chart/table history from local metrics JSONL after service restarts."""
    storage_settings = get_storage_settings()
    telemetry_dir = os.path.abspath(storage_settings.get("telemetry_dir", "./telemetry"))
    if not os.path.isdir(telemetry_dir):
        return

    now_utc = now_utc or datetime.datetime.now(datetime.timezone.utc)
    records = sorted(
        iter_recent_telemetry_metric_entries(telemetry_dir, now_utc),
        key=lambda item: item[0],
    )
    with bee_counts_history_lock:
        bee_counts_history.clear()
        bee_counts_history.extend(entry for _, entry in records)
        prune_bee_counts_history_locked(now_utc.astimezone().replace(tzinfo=None))
    print(f"📈 Loaded {len(bee_counts_history)} bee count rows from the last {BEE_COUNTS_HISTORY_HOURS}h.")


def get_video_mimetype(file_path):
    """Tell the browser the real container type for direct and cached playback files."""
    _, extension = os.path.splitext(file_path)
    extension = extension.lower()
    if extension == '.webm':
        return 'video/webm'
    if extension == '.mov':
        return 'video/quicktime'
    return 'video/mp4'


def get_playback_cache_directory():
    """Keep browser-compatible derivatives out of the main video list."""
    cache_dir = os.path.join(get_videos_directory(), '.playback_cache')
    os.makedirs(cache_dir, exist_ok=True)
    return cache_dir


def get_playback_cache_path(source_path):
    source_stat = os.stat(source_path)
    source_name = os.path.basename(source_path)
    cache_name = f"{source_name}.{source_stat.st_mtime_ns}.{source_stat.st_size}.h264.mp4"
    return os.path.join(get_playback_cache_directory(), cache_name)


def delete_playback_cache_files(filename):
    """Remove cached browser-compatible derivatives when the source recording is deleted."""
    cache_dir = os.path.join(get_videos_directory(), '.playback_cache')
    if not os.path.isdir(cache_dir):
        return

    prefix = f"{filename}."
    for cache_filename in os.listdir(cache_dir):
        if not cache_filename.startswith(prefix) or not cache_filename.endswith('.h264.mp4'):
            continue
        try:
            os.remove(os.path.join(cache_dir, cache_filename))
        except OSError as error:
            print(f"⚠️ Could not delete playback cache {cache_filename}: {error}")


def has_browser_supported_video_codec(file_path):
    """Return True when Chrome can usually play the file directly in an HTML video tag."""
    ffprobe_path = shutil.which('ffprobe')
    if not ffprobe_path:
        # Without ffprobe we cannot prove the file is incompatible, so keep the old direct behavior.
        return True

    try:
        result = subprocess.run(
            [
                ffprobe_path,
                '-v',
                'error',
                '-select_streams',
                'v:0',
                '-show_entries',
                'stream=codec_name',
                '-of',
                'default=noprint_wrappers=1:nokey=1',
                file_path,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return True

    codec_name = result.stdout.strip().splitlines()[0].lower() if result.stdout.strip() else ''
    _, extension = os.path.splitext(file_path)
    extension = extension.lower()
    if extension in {'.mp4', '.m4v', '.mov'}:
        return codec_name in {'h264', 'av1'}
    if extension == '.webm':
        return codec_name in {'vp8', 'vp9', 'av1'}
    return False


def get_browser_playback_video_path(source_path):
    """Create an H.264 MP4 derivative for codecs like OpenCV mp4v that Chrome will not play."""
    if has_browser_supported_video_codec(source_path):
        return source_path

    ffmpeg_path = shutil.which('ffmpeg')
    if not ffmpeg_path:
        print(f"⚠️ Cannot create browser-compatible video because ffmpeg is not installed: {source_path}")
        return source_path

    cache_path = get_playback_cache_path(source_path)
    if os.path.isfile(cache_path):
        return cache_path

    tmp_cache_path = f"{cache_path}.tmp"
    try:
        subprocess.run(
            [
                ffmpeg_path,
                '-y',
                '-i',
                source_path,
                '-an',
                '-c:v',
                'libx264',
                '-preset',
                'veryfast',
                '-crf',
                '23',
                '-pix_fmt',
                'yuv420p',
                '-movflags',
                '+faststart',
                tmp_cache_path,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
        os.replace(tmp_cache_path, cache_path)
        return cache_path
    except (OSError, subprocess.SubprocessError) as error:
        try:
            if os.path.exists(tmp_cache_path):
                os.remove(tmp_cache_path)
        except OSError:
            pass
        print(f"⚠️ Failed to create browser-compatible video for {source_path}: {error}")
        return source_path


def generate_frames(get_frame):
    while not shutdown_requested.is_set():
        with frame_lock:
            frame = get_frame()

        if frame is None:
            # Keep preview clients informed instead of leaving the MJPEG response empty
            # when the USB camera is missing, unplugged, or still starting.
            frame = create_camera_status_frame()
            time.sleep(1)

        flag, encodedImage = cv2.imencode(".jpg", frame)
        if not flag:
            time.sleep(0.2)
            continue

        yield(b'--frame\r\n' b'Content-Type: image/jpeg\r\n\r\n' +
              bytearray(encodedImage) + b'\r\n')


def get_live_frame_jpeg_bytes():
    with frame_lock:
        frame = yolo_frame.copy() if yolo_frame is not None else video_frame.copy() if video_frame is not None else None

    if frame is None:
        frame = create_camera_status_frame()

    flag, encoded_image = cv2.imencode(".jpg", frame)
    if not flag:
        return None

    return encoded_image.tobytes()


@app.route('/img/<path:path>')
def send_img(path):
    return send_from_directory(os.path.join(os.path.dirname(__file__), '..', 'img'), path)


def get_videos_directory():
    storage_settings = get_storage_settings()
    return os.path.abspath(storage_settings.get('videos_dir', './videos'))


def get_recorded_video_path(filename):
    if not filename or filename != os.path.basename(filename):
        raise ValueError('Invalid video filename')

    _, extension = os.path.splitext(filename)
    if extension.lower() not in VIDEO_FILE_EXTENSIONS:
        raise ValueError('Invalid video file type')

    videos_dir = get_videos_directory()
    file_path = os.path.abspath(os.path.join(videos_dir, filename))
    if os.path.commonpath([videos_dir, file_path]) != videos_dir:
        raise ValueError('Invalid video path')

    return file_path


def delete_recorded_video(filename):
    file_path = get_recorded_video_path(filename)
    if not os.path.isfile(file_path):
        return False

    os.remove(file_path)
    delete_playback_cache_files(filename)
    return True


def delete_all_recorded_videos():
    deleted_count = 0
    errors = []

    for video in list_recorded_videos():
        filename = video['name']
        try:
            if delete_recorded_video(filename):
                deleted_count += 1
        except OSError as error:
            errors.append({'name': filename, 'error': str(error)})
        except ValueError as error:
            errors.append({'name': filename, 'error': str(error)})

    return deleted_count, errors


def list_recorded_videos():
    videos_dir = get_videos_directory()
    if not os.path.isdir(videos_dir):
        return []

    videos = []
    for filename in os.listdir(videos_dir):
        file_path = os.path.join(videos_dir, filename)
        if not os.path.isfile(file_path):
            continue
        _, extension = os.path.splitext(filename)
        if extension.lower() not in VIDEO_FILE_EXTENSIONS:
            continue

        try:
            stat = os.stat(file_path)
        except OSError:
            continue

        videos.append({
            'name': filename,
            'url': f"/local_videos/{quote(filename)}",
            'size_bytes': stat.st_size,
            'modified_at': datetime.datetime.fromtimestamp(stat.st_mtime).isoformat(timespec='seconds'),
        })

    videos.sort(key=lambda video: video['modified_at'], reverse=True)
    return videos


@app.route("/")
def index():
    html = """
   <!doctype html>
   <html lang="en">
     <head>
       <meta charset="UTF-8">
       <meta name="viewport" content="width=device-width, initial-scale=1.0">
       <title>Entrance Observer</title>
       <link rel="preconnect" href="https://fonts.googleapis.com">
       <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
       <link href="https://fonts.googleapis.com/css?family=Open+Sans:300,400,700&subset=latin,cyrillic&display=swap" rel="stylesheet">
       <style>
         :root {
           --color-page: #ffffff;
           --color-menu: #f8f8f8;
           --color-muted: #ececec;
           --color-border: #c5c5c5;
           --color-text: #222222;
           --color-secondary: #555555;
           --color-accent: #0248ff;
           --color-warning: #ffd900;
           --shadow-card: 0 8px 24px rgba(0, 0, 0, 0.06);
         }

         * {
           box-sizing: border-box;
           font-family: 'Open Sans', sans-serif;
         }

         html,
         body {
           margin: 0;
           min-height: 100%;
           background: var(--color-page);
           color: var(--color-text);
         }

         body {
           min-height: 100vh;
         }

         a {
           color: inherit;
           text-decoration: none;
         }

         h1,
         h2,
         h3 {
           margin: 0;
           font-weight: 700;
         }

         p {
           margin: 0;
         }

         .app-shell {
           display: flex;
           min-height: 100vh;
         }

         .side-menu {
           flex: 0 0 220px;
           width: 220px;
           background: var(--color-menu);
           border-right: 1px solid var(--color-border);
           display: flex;
           flex-direction: column;
           padding: 18px 14px;
         }

         .menu-title {
           padding: 6px 10px 18px;
           border-bottom: 1px solid var(--color-border);
           margin-bottom: 12px;
         }

         .menu-title strong {
           display: block;
           font-size: 18px;
           line-height: 1.2;
         }

         .menu-title span {
           display: block;
           margin-top: 5px;
           color: var(--color-secondary);
           font-size: 12px;
         }

         .menu-section {
           display: flex;
           flex-direction: column;
           gap: 4px;
           list-style: none;
           margin: 0;
           padding: 0;
         }

         .menu-link {
           border: 1px solid transparent;
           border-radius: 8px;
           color: #555;
           display: flex;
           align-items: center;
           gap: 9px;
           padding: 10px;
           font-size: 14px;
           line-height: 1.2;
           transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease;
         }

         .menu-link:hover,
         .menu-link.active {
           background: #ffffff;
           border-color: var(--color-border);
           color: #000000;
         }

         .menu-link.active {
           font-weight: 700;
         }

         .menu-icon {
           display: inline-flex;
           align-items: center;
           justify-content: center;
           width: 20px;
           height: 20px;
           color: #8a8f98;
         }

         .menu-footer {
           margin-top: auto;
           padding: 18px 10px 0;
           color: var(--color-secondary);
           font-size: 12px;
           display: flex;
           flex-direction: column;
           gap: 8px;
         }

         .menu-footer a:hover {
           text-decoration: underline;
         }

         .main-column {
           flex: 1;
           min-width: 0;
           display: flex;
           flex-direction: column;
         }

         .top-bar {
           min-height: 76px;
           border-bottom: 1px solid var(--color-border);
           display: flex;
           align-items: center;
           justify-content: flex-start;
           gap: 24px;
           padding: 14px 28px;
           background: #ffffff;
         }

         .page-heading {
           display: flex;
           flex-direction: column;
           gap: 4px;
         }

         .page-heading h1 {
           font-size: 24px;
           line-height: 1.2;
         }

         .page-heading p {
           color: var(--color-secondary);
           font-size: 13px;
         }

         .brand-logo {
           display: flex;
           align-items: center;
           justify-content: center;
           flex-shrink: 0;
           padding: 0 10px 16px;
           margin-bottom: 6px;
         }

         .brand-logo img {
           display: block;
           width: 138px;
           max-width: 100%;
           height: auto;
         }

         .content {
           flex: 1;
           padding: 24px 28px 32px;
           background: #ffffff;
         }
         .content-section[hidden] {
           display: none;
         }


         .camera-status-banner {
           display: flex;
           flex-direction: column;
           gap: 4px;
           margin-bottom: 12px;
           padding: 12px 14px;
           border: 1px solid #f2c94c;
           border-radius: 8px;
           background: #fff8db;
           color: #624a00;
         }

         .camera-status-banner[data-state="ok"] {
           border-color: #b7e4c7;
           background: #eefaf2;
           color: #1b5e20;
         }

         .camera-status-banner[data-state="starting"] {
           border-color: #b8d7ff;
           background: #eef6ff;
           color: #17456b;
         }

         .camera-status-banner[hidden] {
           display: none;
         }

         .camera-status-banner strong {
           font-size: 14px;
         }

         .camera-status-banner span {
           font-size: 13px;
           line-height: 1.35;
         }
         .section-header {
           display: flex;
           align-items: flex-start;
           justify-content: space-between;
           gap: 16px;
           margin-bottom: 16px;
         }

         .section-header h2 {
           font-size: 20px;
         }

         .section-header p {
           color: var(--color-secondary);
           font-size: 13px;
           margin-top: 4px;
         }

         .card {
           background: #ffffff;
           border: 1px solid var(--color-border);
           border-radius: 10px;
           box-shadow: var(--shadow-card);
           padding: 18px;
         }

         .preview-card {
           display: flex;
           flex-direction: column;
           gap: 16px;
         }

         .preview-toolbar {
           display: flex;
           align-items: center;
           justify-content: space-between;
           gap: 12px;
           flex-wrap: wrap;
         }

         .toggle-label {
           display: inline-flex;
           align-items: center;
           gap: 8px;
           color: var(--color-secondary);
           font-size: 14px;
           cursor: pointer;
         }

         .toggle-label input {
           width: 16px;
           height: 16px;
         }

         .hint {
           color: var(--color-secondary);
           font-size: 12px;
         }

         .preview-stack {
           display: flex;
           flex-direction: column;
           align-items: center;
           gap: 12px;
         }

         #video-container {
           position: relative;
           display: inline-block;
           max-width: 100%;
           border-radius: 8px;
           overflow: hidden;
           background: #111;
           border: 1px solid var(--color-border);
         }

         #video-feed-img {
           display: block;
           max-width: 100%;
           height: auto;
         }

         #detection-line {
           position: absolute;
           left: 0;
           width: 100%;
           height: 4px;
           background: #ff2f2f;
           cursor: ns-resize;
           top: {{ detection_line_coefficient * 100 }}%;
           box-shadow: 0 0 0 1px rgba(255, 255, 255, 0.55);
         }

         #detection-rectangle {
           position: absolute;
           border: 3px solid #ff2f2f;
           background: rgba(255, 47, 47, 0.12);
           cursor: move;
           box-shadow: 0 0 0 1px rgba(255, 255, 255, 0.65), inset 0 0 0 1px rgba(255, 255, 255, 0.65);
         }

         .rectangle-handle {
           position: absolute;
           width: 14px;
           height: 14px;
           background: #ffffff;
           border: 2px solid #ff2f2f;
           border-radius: 50%;
         }

         .rectangle-handle.nw {
           left: -8px;
           top: -8px;
           cursor: nwse-resize;
         }

         .rectangle-handle.ne {
           right: -8px;
           top: -8px;
           cursor: nesw-resize;
         }

         .rectangle-handle.sw {
           left: -8px;
           bottom: -8px;
           cursor: nesw-resize;
         }

         .rectangle-handle.se {
           right: -8px;
           bottom: -8px;
           cursor: nwse-resize;
         }

         .hidden-overlay {
           display: none;
         }

         .counting-mode-group {
           display: inline-flex;
           align-items: center;
           gap: 10px;
           flex-wrap: wrap;
         }

         .entrance-label {
           width: 100%;
           text-align: center;
           padding: 10px 12px;
           border: 1px dashed var(--color-border);
           border-radius: 8px;
           color: #424242;
           cursor: pointer;
           font-size: 18px;
           font-weight: 700;
           background: var(--color-menu);
         }

         .controls-container {
           display: grid;
           grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
           gap: 12px;
         }

         .settings-group {
           display: flex;
           flex-direction: column;
           gap: 12px;
         }

         .settings-group h3 {
           color: #424242;
           font-size: 16px;
           margin-bottom: 2px;
         }

         .settings-subsection {
           display: flex;
           flex-direction: column;
           gap: 10px;
           margin-top: 16px;
           padding-top: 16px;
           border-top: 1px solid #e7e7e7;
         }

         .settings-subsection:first-of-type {
           margin-top: 10px;
           padding-top: 0;
           border-top: 0;
         }

         .settings-subsection h4 {
           color: #6b7280;
           font-size: 12px;
           font-weight: 700;
           letter-spacing: 0.06em;
           margin: 0;
           text-transform: uppercase;
         }

         .settings-form {
           display: flex;
           flex-direction: column;
           gap: 0;
           overflow: hidden;
           border: 1px solid #dddddd;
           border-radius: 12px;
           background: #ffffff;
         }

         .settings-field {
           --field-width: 260px;
           display: grid;
           grid-template-columns: minmax(170px, 240px) minmax(0, 1fr);
           align-items: start;
           column-gap: 18px;
           row-gap: 6px;
           padding: 14px 16px;
           border: 0;
           border-bottom: 1px solid #e7e7e7;
           background: linear-gradient(90deg, #fafafa 0, #ffffff 42%);
         }

         .settings-field:last-child {
           border-bottom: 0;
         }

         .settings-field:hover {
           background: #ffffff;
         }

         .settings-field > label {
           color: #424242;
           font-size: 13px;
           font-weight: 700;
           line-height: 1.35;
           padding-top: 10px;
         }

         .settings-field input[type='text'],
         .settings-field input[type='password'],
         .settings-field input[type='number'],
         .settings-field select {
           width: min(100%, var(--field-width));
           max-width: 100%;
           min-height: 40px;
           border: 1px solid var(--color-border);
           border-radius: 8px;
           padding: 9px 11px;
           background: #ffffff;
           color: var(--color-text);
           font-size: 14px;
           box-shadow: inset 0 1px 2px rgba(0, 0, 0, 0.03);
           transition: border-color 0.15s ease, box-shadow 0.15s ease;
         }

         .settings-field input[type='text']:focus,
         .settings-field input[type='password']:focus,
         .settings-field input[type='number']:focus,
         .settings-field select:focus {
           border-color: var(--color-accent);
           box-shadow: 0 0 0 3px rgba(2, 72, 255, 0.12);
           outline: none;
         }

         /* Field width utilities keep IDs compact while URLs and paths remain readable. */

         .field-compact {
           --field-width: 100px;
         }

         .field-short {
           --field-width: 140px;
         }

         .field-medium {
           --field-width: 220px;
         }

         .field-secret,
         .field-directory,
         .field-path {
           --field-width: 360px;
         }

         .field-url {
           --field-width: 520px;
         }

         .field-wide {
           --field-width: 680px;
         }

         .settings-field .hint {
           grid-column: 2;
           line-height: 1.35;
           max-width: var(--field-width);
         }

         .settings-field.toggle-label {
           grid-template-columns: minmax(170px, 1fr) auto;
           align-items: center;
           cursor: pointer;
         }

         .settings-field.toggle-label input[type='checkbox'] {
           grid-column: 2;
           grid-row: 1;
           justify-self: start;
           width: 18px;
           height: 18px;
           margin: 0;
         }

         .settings-actions {
           display: flex;
           align-items: center;
           gap: 12px;
           flex-wrap: wrap;
         }

         .primary-button {
           border: 1px solid var(--color-accent);
           border-radius: 8px;
           background: var(--color-accent);
           color: #ffffff;
           cursor: pointer;
           font-weight: 700;
           padding: 10px 14px;
         }

         .save-status {
           color: var(--color-secondary);
           font-size: 13px;
         }

         .control {
           display: grid;
           grid-template-columns: 130px minmax(120px, 1fr) 48px;
           align-items: center;
           gap: 12px;
           padding: 12px;
           border: 1px solid var(--color-border);
           border-radius: 8px;
           background: var(--color-menu);
         }

         .control label {
           color: #424242;
           font-size: 13px;
           font-weight: 700;
         }

         .control input[type='range'] {
           width: 100%;
           accent-color: var(--color-accent);
         }

         .control span {
           color: var(--color-secondary);
           font-size: 13px;
           text-align: right;
           font-variant-numeric: tabular-nums;
         }

         .stats-grid {
           display: grid;
           grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
           gap: 12px;
           margin-bottom: 16px;
         }

         .metric-card {
           border: 1px solid var(--color-border);
           border-radius: 10px;
           padding: 14px;
           background: var(--color-menu);
         }

         .metric-card span {
           color: var(--color-secondary);
           display: block;
           font-size: 12px;
           margin-bottom: 6px;
         }

         .metric-card strong {
           display: block;
           font-size: 24px;
           line-height: 1.1;
           font-variant-numeric: tabular-nums;
         }

         .charts-grid {
           display: grid;
           grid-template-columns: 1fr;
           gap: 16px;
         }

         .chart-card h3,
         .table-card h3 {
           color: #424242;
           font-size: 16px;
           margin-bottom: 12px;
         }

         .chart-card canvas {
           width: 100% !important;
           max-height: 260px;
         }

         .videos-layout {
           display: grid;
           grid-template-columns: minmax(220px, 320px) minmax(0, 1fr);
           gap: 16px;
           align-items: start;
         }

         .video-list {
           display: flex;
           flex-direction: column;
           gap: 8px;
         }

         .video-list-header {
           display: flex;
           align-items: center;
           justify-content: space-between;
           gap: 12px;
           margin-bottom: 12px;
         }

         .secondary-button,
         .danger-button {
           border: 1px solid var(--color-border);
           border-radius: 8px;
           background: #ffffff;
           color: var(--color-text);
           cursor: pointer;
           font-weight: 700;
           padding: 8px 12px;
         }

         .danger-button {
           border-color: #b42318;
           color: #b42318;
         }

         .secondary-button:disabled,
         .danger-button:disabled {
           cursor: not-allowed;
           opacity: 0.55;
         }

         .video-list-actions,
         .video-preview-actions {
           display: flex;
           align-items: center;
           gap: 8px;
           flex-wrap: wrap;
         }

         .video-item {
           border: 1px solid var(--color-border);
           border-radius: 8px;
           background: var(--color-menu);
           cursor: pointer;
           padding: 10px;
           text-align: left;
         }

         .video-item:hover,
         .video-item.active {
           background: #ffffff;
           border-color: var(--color-accent);
         }

         .video-item strong {
           display: block;
           font-size: 13px;
           overflow-wrap: anywhere;
         }

         .video-item span {
           color: var(--color-secondary);
           display: block;
           font-size: 12px;
           margin-top: 4px;
         }

         .video-preview {
           display: flex;
           flex-direction: column;
           gap: 12px;
         }

         .video-preview video {
           width: 100%;
           max-height: 70vh;
           border-radius: 8px;
           background: #111111;
         }

         .empty-state {
           color: var(--color-secondary);
           font-size: 14px;
           padding: 12px;
           border: 1px dashed var(--color-border);
           border-radius: 8px;
           background: var(--color-menu);
         }

         .table-wrapper {
           overflow-x: auto;
         }

         #bee-counts-table {
           width: 100%;
           min-width: 860px;
           border-collapse: collapse;
           font-size: 13px;
         }

         #bee-counts-table th,
         #bee-counts-table td {
           border-bottom: 1px solid #dddddd;
           padding: 9px 10px;
           text-align: left;
         }

         #bee-counts-table th {
           background: var(--color-menu);
           color: #424242;
           font-weight: 700;
         }

         #bee-counts-table td {
           font-variant-numeric: tabular-nums;
         }

         @media (min-width: 1200px) {
           .charts-grid {
             grid-template-columns: repeat(3, minmax(0, 1fr));
           }
         }

         @media (max-width: 760px) {
           .app-shell {
             flex-direction: column;
           }

           .side-menu {
             width: 100%;
             flex: 0 0 auto;
             border-right: none;
             border-bottom: 1px solid var(--color-border);
             padding: 12px;
           }

           .menu-title {
             padding: 4px 6px 10px;
             margin-bottom: 8px;
           }

           .menu-section {
             flex-direction: row;
             overflow-x: auto;
           }

           .menu-link {
             white-space: nowrap;
           }

           .menu-footer {
             display: none;
           }

           .top-bar,
           .content {
             padding-left: 16px;
             padding-right: 16px;
           }

           .top-bar {
             align-items: flex-start;
           }

           .page-heading h1 {
             font-size: 20px;
           }

           .brand-logo img {
             width: 110px;
           }

          .settings-field,
          .settings-field.toggle-label {
            grid-template-columns: 1fr;
          }

          .settings-field > label {
            padding-top: 0;
          }

          .settings-field .hint,
          .settings-field.toggle-label input[type='checkbox'] {
            grid-column: 1;
          }

           .control {
             grid-template-columns: 1fr;
             gap: 8px;
           }

           .control span {
             text-align: left;
           }

           .videos-layout {
             grid-template-columns: 1fr;
           }
         }
       </style>
     </head>
     <body>
       <div class="app-shell">
         <nav class="side-menu" aria-label="Entrance observer sections">
           <a class="brand-logo" href="https://app.gratheon.com/apiaries" target="_blank" rel="noreferrer" aria-label="Open Gratheon app">
             <img src="{{ url_for('send_img', path='gratheon.png') }}" alt="Gratheon Logo">
           </a>
           <div class="menu-title">
             <strong>Entrance Observer</strong>
             <span>Local device UI</span>
           </div>
           <ul class="menu-section">
             <li>
               <a class="menu-link active" href="#camera-preview" data-section-link="camera-preview">
                 <span class="menu-icon" aria-hidden="true">▣</span>
                 <span>Camera Preview</span>
               </a>
             </li>
             <li>
               <a class="menu-link" href="#telemetry-settings" data-section-link="telemetry-settings">
                 <span class="menu-icon" aria-hidden="true">⇄</span>
                 <span>Telemetry</span>
               </a>
             </li>
             <li>
               <a class="menu-link" href="#night-mode-settings" data-section-link="night-mode-settings">
                 <span class="menu-icon" aria-hidden="true">☾</span>
                 <span>Night Mode</span>
               </a>
             </li>
             <li>
               <a class="menu-link" href="#video-settings" data-section-link="video-settings">
                 <span class="menu-icon" aria-hidden="true">▤</span>
                 <span>Video Settings</span>
               </a>
             </li>
             <li>
               <a class="menu-link" href="#storage-settings" data-section-link="storage-settings">
                 <span class="menu-icon" aria-hidden="true">▥</span>
                 <span>Storage</span>
               </a>
             </li>
             <li>
               <a class="menu-link" href="#camera-settings" data-section-link="camera-settings">
                 <span class="menu-icon" aria-hidden="true">⚙</span>
                 <span>Camera Settings</span>
               </a>
             </li>
             <li>
               <a class="menu-link" href="#videos" data-section-link="videos">
                 <span class="menu-icon" aria-hidden="true">▶</span>
                 <span>Videos</span>
               </a>
             </li>
             <li>
               <a class="menu-link" href="#statistics" data-section-link="statistics">
                 <span class="menu-icon" aria-hidden="true">↗</span>
                 <span>Statistics</span>
               </a>
             </li>
           </ul>
           <div class="menu-footer">
             <a href="https://gratheon.com/docs/entrance-observer/" target="_blank" rel="noreferrer">Docs</a>
             <a href="https://gratheon.com/terms" target="_blank" rel="noreferrer">Terms of Use</a>
             <a href="https://gratheon.com/privacy" target="_blank" rel="noreferrer">Privacy policy</a>
           </div>
         </nav>

         <main class="main-column">
           <header class="top-bar">
            <div class="page-heading">
              <h1>Beehive entrance monitor</h1>
              <p>Camera stream, device settings, and live traffic metrics.</p>
            </div>
          </header>

           <div class="content">
             <section id="camera-preview" class="content-section" data-section="camera-preview">
               <div class="section-header">
                 <div>
                   <h2>Camera Preview</h2>
                   <p>Use the detection line and entrance marker to calibrate bee direction.</p>
                 </div>
               </div>

               <div id="camera-status-banner" class="camera-status-banner" data-state="starting" role="status" aria-live="polite">
                 <strong id="camera-status-message">Camera is starting...</strong>
                 <span id="camera-status-detail">Waiting for the observer worker to initialize camera capture.</span>
               </div>
               <div class="card preview-card">
                 <div class="preview-toolbar">
                   <label class="toggle-label">
                     <input type="checkbox" id="feed-toggle">
                     Show Live Feed
                   </label>
                   <span class="hint" id="counting-mode-hint">Drag the red line to change the counting boundary.</span>
                   <div class="counting-mode-group" aria-label="Counting boundary mode">
                     <strong>Boundary:</strong>
                     <label class="toggle-label">
                       <input type="radio" name="counting-mode" value="line" {% if counting_mode == 'line' %}checked{% endif %}>
                       Line
                     </label>
                     <label class="toggle-label">
                       <input type="radio" name="counting-mode" value="rectangle" {% if counting_mode == 'rectangle' %}checked{% endif %}>
                       Rectangle
                     </label>
                   </div>
                 </div>

                 <div class="preview-stack" id="preview-stack">
                   <div id="hive-entrance-label" class="entrance-label {% if counting_mode != 'line' %}hidden-overlay{% endif %}">&darr; Hive Entrance &darr;</div>
                   <div id="video-container">
                     <img id="video-feed-img" src="{{ url_for('video_feed_yolo') }}" alt="Camera stream with bee detection overlay">
                     <div id="detection-line" class="{% if counting_mode != 'line' %}hidden-overlay{% endif %}" aria-label="Detection line"></div>
                     <div id="detection-rectangle" class="{% if counting_mode != 'rectangle' %}hidden-overlay{% endif %}" aria-label="Detection rectangle">
                       <span class="rectangle-handle nw" data-handle="nw"></span>
                       <span class="rectangle-handle ne" data-handle="ne"></span>
                       <span class="rectangle-handle sw" data-handle="sw"></span>
                       <span class="rectangle-handle se" data-handle="se"></span>
                     </div>
                   </div>
                 </div>
               </div>
             </section>

            <section id="telemetry-settings" class="content-section" data-section="telemetry-settings" hidden>
              <div class="section-header">
                <div>
                  <h2>Telemetry Settings</h2>
                  <p>Connection details used to send movement metrics and video detections to Gratheon.</p>
                </div>
              </div>

              <div class="settings-group">
                <div class="card">
                  <h3>Telemetry</h3>
                  <div class="settings-subsection">
                    <h4>Credentials</h4>
                    <div class="settings-form">
                      <div class="settings-field field-secret">
                        <label for="api_token">API token</label>
                        <input type="password" id="api_token" name="api_token" autocomplete="off" placeholder="{{ 'Configured' if api_token_configured else 'Paste token' }}">
                        <span class="hint">Leave blank to keep the current token. Stored locally in settings.</span>
                      </div>
                    </div>
                  </div>

                  <div class="settings-subsection">
                    <h4>Hive mapping</h4>
                    <div class="settings-form">
                      <div class="settings-field field-short">
                        <label for="hive_id">Hive ID</label>
                        <input type="text" id="hive_id" name="hive_id" value="{{ telemetry_settings.hive_id }}">
                      </div>
                      <div class="settings-field field-short">
                        <label for="section_id">Section / box ID</label>
                        <input type="text" id="section_id" name="section_id" value="{{ telemetry_settings.section_id }}">
                      </div>
                    </div>
                  </div>

                  <div class="settings-subsection">
                    <h4>Telemetry endpoints</h4>
                    <div class="settings-form">
                      <div class="settings-field field-url">
                        <label for="base_url">Telemetry base URL</label>
                        <input type="text" id="base_url" name="base_url" value="{{ telemetry_settings.base_url }}">
                      </div>
                      <div class="settings-field field-path">
                        <label for="upload_path">Telemetry upload path</label>
                        <input type="text" id="upload_path" name="upload_path" value="{{ telemetry_settings.upload_path }}">
                      </div>
                      <div class="settings-field field-url">
                        <label for="upload_url">Full telemetry upload URL override</label>
                        <input type="text" id="upload_url" name="upload_url" value="{{ telemetry_settings.upload_url }}" placeholder="Optional">
                      </div>
                      <div class="settings-field field-url">
                        <label for="video_upload_url">Video upload GraphQL URL</label>
                        <input type="text" id="video_upload_url" name="video_upload_url" value="{{ telemetry_settings.video_upload_url }}">
                      </div>
                    </div>
                  </div>
                </div>

                <div class="settings-actions">
                  <button type="button" class="primary-button save-app-settings">Save telemetry settings</button>
                  <span class="save-status app-settings-status" role="status"></span>
                </div>
              </div>
            </section>

            <section id="night-mode-settings" class="content-section" data-section="night-mode-settings" hidden>
              <div class="section-header">
                <div>
                  <h2>Night Mode Settings</h2>
                  <p>Control when recording and AI processing should pause outside daylight hours.</p>
                </div>
              </div>

              <div class="settings-group">
                <div class="card">
                  <h3>Night mode</h3>
                  <div class="settings-form">
                    <label class="settings-field toggle-label" for="night_mode_enabled">
                      <input type="checkbox" id="night_mode_enabled" name="enabled" {% if night_mode_settings.enabled %}checked{% endif %}>
                      Pause recording and AI processing at night
                    </label>
                    <div class="settings-field field-compact">
                      <label for="day_start_hour">Day starts at hour</label>
                      <input type="number" id="day_start_hour" name="day_start_hour" min="0" max="23" value="{{ night_mode_settings.day_start_hour }}">
                      <span class="hint">0-23, default 6.</span>
                    </div>
                    <div class="settings-field field-compact">
                      <label for="day_end_hour">Day ends at hour</label>
                      <input type="number" id="day_end_hour" name="day_end_hour" min="0" max="23" value="{{ night_mode_settings.day_end_hour }}">
                      <span class="hint">0-23, default 22. Set start and end equal to process all day.</span>
                    </div>
                  </div>
                </div>

                <div class="settings-actions">
                  <button type="button" class="primary-button save-app-settings">Save night mode settings</button>
                  <span class="save-status app-settings-status" role="status"></span>
                </div>
              </div>
            </section>

            <section id="video-settings" class="content-section" data-section="video-settings" hidden>
              <div class="section-header">
                <div>
                  <h2>Video Settings</h2>
                  <p>Configure camera capture, detection video dimensions, chunking, and uploads.</p>
                </div>
              </div>

              <div class="settings-group">
                <div class="card">
                  <h3>Video capture and upload</h3>
                  <div class="settings-form">
                    <div class="settings-field field-compact">
                      <label for="video_fps">Requested camera FPS</label>
                      <input type="number" id="video_fps" min="1" max="120" value="{{ video_settings.fps }}">
                    </div>
                    <div class="settings-field field-short">
                      <label for="width_px">Capture width</label>
                      <input type="number" id="width_px" min="160" max="3840" value="{{ video_settings.width_px }}">
                    </div>
                    <div class="settings-field field-short">
                      <label for="height_px">Capture height</label>
                      <input type="number" id="height_px" min="120" max="2160" value="{{ video_settings.height_px }}">
                    </div>
                    <div class="settings-field field-short">
                      <label for="detect_video_width">Detection upload width</label>
                      <input type="number" id="detect_video_width" min="160" max="3840" value="{{ video_settings.detect_video_width }}">
                      <span class="hint">Lower this when network upload bandwidth is limited.</span>
                    </div>
                    <div class="settings-field field-short">
                      <label for="detect_video_height">Detection upload height</label>
                      <input type="number" id="detect_video_height" min="120" max="2160" value="{{ video_settings.detect_video_height }}">
                    </div>
                    <div class="settings-field field-short">
                      <label for="video_chunk_length_sec">Video chunk length, seconds</label>
                      <input type="number" id="video_chunk_length_sec" min="5" max="600" value="{{ video_settings.video_chunk_length_sec }}">
                    </div>
                    <div class="settings-field field-compact">
                      <label for="upload_max_fps">Upload video FPS cap</label>
                      <input type="number" id="upload_max_fps" min="0" max="120" value="{{ video_settings.upload_max_fps }}">
                      <span class="hint">0 disables the cap. Lower values reduce uploaded detection video size.</span>
                    </div>
                    <div class="settings-field field-compact">
                      <label for="bee_confidence_threshold">Bee confidence threshold</label>
                      <input type="number" id="bee_confidence_threshold" min="0" max="1" step="0.01" value="{{ video_settings.bee_confidence_threshold }}">
                      <span class="hint">Detections below this confidence are not shown in preview or used for counting. 0.5 means 50%.</span>
                    </div>
                    <div class="settings-field field-compact">
                      <label for="bee_max_detections">Max bees per frame</label>
                      <input type="number" id="bee_max_detections" min="1" max="5000" value="{{ video_settings.bee_max_detections }}">
                      <span class="hint">YOLO max_det limit. Increase this when dense entrance traffic clips detections.</span>
                    </div>
                    <label class="settings-field toggle-label" for="auto_calibrate_fps">
                      <input type="checkbox" id="auto_calibrate_fps" {% if video_settings.auto_calibrate_fps %}checked{% endif %}>
                      Auto-calibrate sustainable camera FPS
                    </label>
                    <label class="settings-field toggle-label" for="upload_videos_enabled">
                      <input type="checkbox" id="upload_videos_enabled" {% if video_settings.upload_videos_enabled %}checked{% endif %}>
                      Upload detection videos
                    </label>
                    <label class="settings-field toggle-label" for="pose_enabled">
                      <input type="checkbox" id="pose_enabled" {% if video_settings.pose_enabled %}checked{% endif %}>
                      Estimate bee poses and head-to-head contacts (experimental)
                    </label>
                  </div>
                </div>

                <div class="settings-actions">
                  <button type="button" class="primary-button save-app-settings">Save video settings</button>
                  <span class="save-status app-settings-status" role="status"></span>
                </div>
              </div>
            </section>

            <section id="storage-settings" class="content-section" data-section="storage-settings" hidden>
              <div class="section-header">
                <div>
                  <h2>Storage Settings</h2>
                  <p>Configure local directories, retention windows, and managed storage limits.</p>
                </div>
              </div>

              <div class="settings-group">
                <div class="card">
                  <h3>Storage by data type</h3>
                  <div class="settings-subsection">
                    <h4>Video recordings</h4>
                    <div class="settings-form">
                      <div class="settings-field field-directory">
                        <label for="videos_dir">Videos directory</label>
                        <input type="text" id="videos_dir" value="{{ storage_settings.videos_dir }}">
                      </div>
                      <div class="settings-field field-short">
                        <label for="video_retention_minutes">Raw video retention, minutes</label>
                        <input type="number" id="video_retention_minutes" min="1" value="{{ storage_settings.video_retention_minutes }}">
                      </div>
                      <div class="settings-field field-short">
                        <label for="detect_video_retention_minutes">Detection video retention, minutes</label>
                        <input type="number" id="detect_video_retention_minutes" min="1" value="{{ storage_settings.detect_video_retention_minutes }}">
                      </div>
                      <label class="settings-field toggle-label" for="delete_uploaded_videos">
                        <input type="checkbox" id="delete_uploaded_videos" {% if storage_settings.delete_uploaded_videos %}checked{% endif %}>
                        Delete local videos after successful upload
                      </label>
                    </div>
                  </div>

                  <div class="settings-subsection">
                    <h4>Telemetry logs</h4>
                    <div class="settings-form">
                      <div class="settings-field field-directory">
                        <label for="telemetry_dir">Telemetry directory</label>
                        <input type="text" id="telemetry_dir" value="{{ storage_settings.telemetry_dir }}">
                        <span class="hint">Local JSONL metrics and track history.</span>
                      </div>
                      <div class="settings-field field-short">
                        <label for="telemetry_retention_days">Telemetry retention, days</label>
                        <input type="number" id="telemetry_retention_days" min="1" value="{{ storage_settings.telemetry_retention_days }}">
                      </div>
                    </div>
                  </div>

                  <div class="settings-subsection">
                    <h4>Processing run artifacts</h4>
                    <div class="settings-form">
                      <div class="settings-field field-directory">
                        <label for="runs_dir">Run artifacts directory</label>
                        <input type="text" id="runs_dir" value="{{ storage_settings.runs_dir }}">
                        <span class="hint">Temporary/debug files produced by detection or training runs.</span>
                      </div>
                      <div class="settings-field field-short">
                        <label for="runs_retention_days">Run artifacts retention, days</label>
                        <input type="number" id="runs_retention_days" min="1" value="{{ storage_settings.runs_retention_days }}">
                      </div>
                    </div>
                  </div>

                  <div class="settings-subsection">
                    <h4>Disk guard</h4>
                    <div class="settings-form">
                      <div class="settings-field field-medium">
                        <label for="min_free_disk_mb">Minimum free disk, MB</label>
                        <input type="number" id="min_free_disk_mb" min="0" value="{{ storage_settings.min_free_disk_mb }}">
                        <span class="hint">Old managed files are deleted until at least this much disk is free.</span>
                      </div>
                      <div class="settings-field field-medium">
                        <label for="max_managed_storage_mb">Max managed storage, MB</label>
                        <input type="number" id="max_managed_storage_mb" min="0" value="{{ storage_settings.max_managed_storage_mb }}">
                        <span class="hint">0 means unlimited; disk free guard still applies.</span>
                      </div>
                    </div>
                  </div>
                </div>

                <div class="settings-actions">
                  <button type="button" class="primary-button save-app-settings">Save storage settings</button>
                  <span class="save-status app-settings-status" role="status"></span>
                </div>
              </div>
            </section>

            <section id="camera-settings" class="content-section" data-section="camera-settings" hidden>
              <div class="section-header">
                <div>
                  <h2>Camera Settings</h2>
                  <p>Adjust camera image properties. Slider changes are applied and saved immediately.</p>
                </div>
              </div>

              <div class="settings-group">
                <div class="card controls-container">
                  <div class="control">
                    <label for="brightness">Brightness</label>
                    <input type="range" id="brightness" name="brightness" min="0" max="255" value="{{ camera_properties.brightness }}">
                    <span id="brightness-value">{{ camera_properties.brightness }}</span>
                  </div>
                  <div class="control">
                    <label for="contrast">Contrast</label>
                    <input type="range" id="contrast" name="contrast" min="0" max="255" value="{{ camera_properties.contrast }}">
                    <span id="contrast-value">{{ camera_properties.contrast }}</span>
                  </div>
                  <div class="control">
                    <label for="saturation">Saturation</label>
                    <input type="range" id="saturation" name="saturation" min="0" max="255" value="{{ camera_properties.saturation }}">
                    <span id="saturation-value">{{ camera_properties.saturation }}</span>
                  </div>
                  <div class="control">
                    <label for="gain">Gain</label>
                    <input type="range" id="gain" name="gain" min="0" max="255" value="{{ camera_properties.gain }}">
                    <span id="gain-value">{{ camera_properties.gain }}</span>
                  </div>
                  <div class="control">
                    <label for="exposure">Exposure</label>
                    <input type="range" id="exposure" name="exposure" min="-10" max="0" value="{{ camera_properties.exposure }}">
                    <span id="exposure-value">{{ camera_properties.exposure }}</span>
                  </div>
                  <div class="control">
                    <label for="white_balance_temperature">White Balance</label>
                    <input type="range" id="white_balance_temperature" name="white_balance_temperature" min="2000" max="6500" value="{{ camera_properties.white_balance_temperature }}">
                    <span id="white_balance_temperature-value">{{ camera_properties.white_balance_temperature }}</span>
                  </div>
                  <div class="control">
                    <label for="gamma">Gamma</label>
                    <input type="range" id="gamma" name="gamma" min="1" max="500" value="{{ camera_properties.gamma }}">
                    <span id="gamma-value">{{ camera_properties.gamma }}</span>
                  </div>
                  <div class="control">
                    <label for="sharpness">Sharpness</label>
                    <input type="range" id="sharpness" name="sharpness" min="0" max="255" value="{{ camera_properties.sharpness }}">
                    <span id="sharpness-value">{{ camera_properties.sharpness }}</span>
                  </div>
                  <div class="control">
                    <label for="backlight">Backlight Comp</label>
                    <input type="range" id="backlight" name="backlight" min="0" max="2" value="{{ camera_properties.backlight }}">
                    <span id="backlight-value">{{ camera_properties.backlight }}</span>
                  </div>
                </div>
              </div>
            </section>

             <section id="videos" class="content-section" data-section="videos" hidden>
               <div class="section-header">
                 <div>
                   <h2>Videos</h2>
                   <p>Recorded local video chunks from the configured videos directory.</p>
                 </div>
               </div>

               <div class="videos-layout">
                 <div class="card">
                   <div class="video-list-header">
                     <h3>Recorded videos</h3>
                     <div class="video-list-actions">
                       <button type="button" class="secondary-button" id="refresh-videos">Refresh</button>
                       <button type="button" class="danger-button" id="delete-all-videos" disabled>Delete all</button>
                     </div>
                   </div>
                   <div id="videos-list" class="video-list" aria-live="polite">
                     <div class="empty-state">Loading videos...</div>
                   </div>
                 </div>

                 <div class="card video-preview">
                   <h3 id="video-preview-title">Select a video</h3>
                   <video id="video-preview-player" controls preload="metadata"></video>
                   <p class="hint" id="video-preview-meta">Choose a video from the list to preview it here.</p>
                   <div class="video-preview-actions">
                     <button type="button" class="danger-button" id="delete-selected-video" disabled>Delete selected</button>
                   </div>
                 </div>
               </div>
             </section>

             <section id="statistics" class="content-section" data-section="statistics" hidden>
               <div class="section-header">
                 <div>
                   <h2>Statistics</h2>
                   <p>Recent bee traffic, detection, speed, and interaction metrics.</p>
                 </div>
               </div>

               <div class="stats-grid" aria-label="Latest metrics">
                 <div class="metric-card">
                   <span>Incoming</span>
                   <strong id="metric-incoming">--</strong>
                 </div>
                 <div class="metric-card">
                   <span>Outgoing</span>
                   <strong id="metric-outgoing">--</strong>
                 </div>
                 <div class="metric-card">
                   <span>Net Flow</span>
                   <strong id="metric-net-flow">--</strong>
                 </div>
                 <div class="metric-card">
                   <span>Detected</span>
                   <strong id="metric-detected">--</strong>
                 </div>
               </div>

               <div class="charts-grid">
                 <div class="card chart-card">
                   <h3>Bee Traffic</h3>
                   <canvas id="traffic-chart" width="400" height="160"></canvas>
                 </div>
                 <div class="card chart-card">
                   <h3>Bee Detection</h3>
                   <canvas id="detection-chart" width="400" height="160"></canvas>
                 </div>
                 <div class="card chart-card">
                   <h3>Bee Speed</h3>
                   <canvas id="speed-chart" width="400" height="160"></canvas>
                 </div>
               </div>

               <div class="card table-card" style="margin-top: 16px;">
                 <h3>Recent measurements</h3>
                 <div class="table-wrapper">
                   <table id="bee-counts-table">
                     <thead>
                       <tr>
                         <th>Time</th>
                         <th>Incoming</th>
                         <th>Outgoing</th>
                         <th>Net Flow</th>
                         <th>Detected</th>
                         <th>Avg Speed</th>
                         <th>P95 Speed</th>
                         <th>Stationary</th>
                         <th>Interactions</th>
                       </tr>
                     </thead>
                     <tbody></tbody>
                   </table>
                 </div>
               </div>
             </section>
           </div>
         </main>
       </div>

       <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
       <script>
         const sections = Array.from(document.querySelectorAll('[data-section]'));
         const sectionLinks = Array.from(document.querySelectorAll('[data-section-link]'));
         const sectionAliases = {
           settings: 'telemetry-settings',
         };

         function showSection(sectionId) {
           const resolvedSectionId = sectionAliases[sectionId] || sectionId;
           const targetSection = sections.find(section => section.dataset.section === resolvedSectionId) || sections[0];
           sections.forEach(section => {
             section.hidden = section !== targetSection;
           });
           sectionLinks.forEach(link => {
             const isActive = link.dataset.sectionLink === targetSection.dataset.section;
             link.classList.toggle('active', isActive);
             link.setAttribute('aria-current', isActive ? 'page' : 'false');
           });

          if (targetSection.dataset.section === 'statistics') {
            setTimeout(() => {
              if (typeof trafficChart !== 'undefined' && trafficChart) trafficChart.resize();
              if (typeof detectionChart !== 'undefined' && detectionChart) detectionChart.resize();
              if (typeof speedChart !== 'undefined' && speedChart) speedChart.resize();
            }, 0);
          }

          if (targetSection.dataset.section === 'videos' && typeof loadVideos === 'function') {
            loadVideos();
          }
         }

         sectionLinks.forEach(link => {
           link.addEventListener('click', (event) => {
             event.preventDefault();
             const sectionId = link.dataset.sectionLink;
             history.replaceState(null, '', `#${sectionId}`);
             showSection(sectionId);
           });
         });

         showSection((window.location.hash || '#camera-preview').slice(1));
       </script>
       <script>
         const videosList = document.getElementById('videos-list');
         const refreshVideosButton = document.getElementById('refresh-videos');
         const deleteAllVideosButton = document.getElementById('delete-all-videos');
         const videoPreviewPlayer = document.getElementById('video-preview-player');
         const videoPreviewTitle = document.getElementById('video-preview-title');
         const videoPreviewMeta = document.getElementById('video-preview-meta');
         const deleteSelectedVideoButton = document.getElementById('delete-selected-video');
         let videosLoaded = false;
         let selectedVideo = null;

         function formatBytes(bytes) {
           const number = Number(bytes);
           if (!Number.isFinite(number) || number <= 0) return '0 B';
           const units = ['B', 'KB', 'MB', 'GB'];
           const index = Math.min(Math.floor(Math.log(number) / Math.log(1024)), units.length - 1);
           return `${(number / Math.pow(1024, index)).toFixed(index === 0 ? 0 : 1)} ${units[index]}`;
         }

         function formatVideoDate(value) {
           const date = new Date(value);
           return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
         }

         function setVideoActionsEnabled(enabled) {
           deleteSelectedVideoButton.disabled = !enabled;
         }

         function setAllVideoActionsEnabled(enabled) {
           deleteAllVideosButton.disabled = !enabled;
         }

         function clearSelectedVideo(title = 'No videos available', meta = 'Recorded video chunks will appear here.') {
           selectedVideo = null;
           videoPreviewTitle.textContent = title;
           videoPreviewPlayer.removeAttribute('src');
           videoPreviewPlayer.load();
           videoPreviewMeta.textContent = meta;
           setVideoActionsEnabled(false);
         }

         function selectVideo(video, button) {
           selectedVideo = video;
           Array.from(document.querySelectorAll('.video-item')).forEach(item => item.classList.remove('active'));
           if (button) button.classList.add('active');
           videoPreviewTitle.textContent = video.name;
           videoPreviewPlayer.src = video.url;
           videoPreviewPlayer.load();
           videoPreviewMeta.textContent = `${formatBytes(video.size_bytes)} · modified ${formatVideoDate(video.modified_at)}`;
           setVideoActionsEnabled(true);
         }

         function renderVideos(videos) {
           videosList.innerHTML = '';
           setAllVideoActionsEnabled(videos.length > 0);

           if (!videos.length) {
             const empty = document.createElement('div');
             empty.className = 'empty-state';
             empty.textContent = 'No videos found in the configured videos directory.';
             videosList.appendChild(empty);
             clearSelectedVideo();
             return;
           }

           videos.forEach((video, index) => {
             const button = document.createElement('button');
             button.type = 'button';
             button.className = 'video-item';

             const title = document.createElement('strong');
             title.textContent = video.name;
             const meta = document.createElement('span');
             meta.textContent = `${formatBytes(video.size_bytes)} · ${formatVideoDate(video.modified_at)}`;

             button.appendChild(title);
             button.appendChild(meta);
             button.addEventListener('click', () => selectVideo(video, button));
             videosList.appendChild(button);

             if (index === 0) {
               selectVideo(video, button);
             }
           });
         }

         function loadVideos(force = false) {
           if (videosLoaded && !force) return;
           videosLoaded = true;
           videosList.innerHTML = '<div class="empty-state">Loading videos...</div>';
           setAllVideoActionsEnabled(false);
           setVideoActionsEnabled(false);

           fetch('/api/videos')
             .then(response => {
               if (!response.ok) throw new Error('Failed to load videos');
               return response.json();
             })
             .then(renderVideos)
             .catch(error => {
               videosLoaded = false;
               videosList.innerHTML = '';
               setAllVideoActionsEnabled(false);
               clearSelectedVideo('Unable to load videos', 'Fix the error and refresh the list.');
               const empty = document.createElement('div');
               empty.className = 'empty-state';
               empty.textContent = error.message;
               videosList.appendChild(empty);
             });
         }

         function refreshVideos() {
           videosLoaded = false;
           loadVideos(true);
         }

         function deleteVideoRequest(url) {
           return fetch(url, { method: 'DELETE' })
             .then(response => response.json().catch(() => ({})).then(data => {
               if (!response.ok) {
                 throw new Error(data.error || 'Failed to delete video');
               }
               return data;
             }));
         }

         function deleteSelectedVideo() {
           if (!selectedVideo) return;
           if (!confirm(`Delete video file "${selectedVideo.name}"? This cannot be undone.`)) return;

           setVideoActionsEnabled(false);
           deleteVideoRequest(`/api/videos/${encodeURIComponent(selectedVideo.name)}`)
             .then(refreshVideos)
             .catch(error => {
               alert(error.message);
               setVideoActionsEnabled(true);
             });
         }

         function deleteAllVideos() {
           if (!confirm('Delete all video files from the configured videos directory? This cannot be undone.')) return;

           setAllVideoActionsEnabled(false);
           setVideoActionsEnabled(false);
           deleteVideoRequest('/api/videos')
             .then(data => {
               if (data.errors && data.errors.length) {
                 alert(`Deleted ${data.deleted_count || 0} videos, but ${data.errors.length} failed.`);
               }
               refreshVideos();
             })
             .catch(error => {
               alert(error.message);
               refreshVideos();
             });
         }

         refreshVideosButton.addEventListener('click', refreshVideos);
         deleteSelectedVideoButton.addEventListener('click', deleteSelectedVideo);
         deleteAllVideosButton.addEventListener('click', deleteAllVideos);

         if ((window.location.hash || '#camera-preview').slice(1) === 'videos') {
           loadVideos();
         }
       </script>
       <script>
         let trafficChart, detectionChart, speedChart;

         function formatNumber(value, digits = 0) {
           const number = Number(value);
           if (!Number.isFinite(number)) return '--';
           return number.toFixed(digits);
         }

         function updateMetric(id, value, digits = 0) {
           const element = document.getElementById(id);
           if (element) element.textContent = formatNumber(value, digits);
         }

         function fetchBeeCounts() {
           fetch('/api/bee_counts')
             .then(response => response.json())
             .then(data => {
               const tableBody = document.querySelector('#bee-counts-table tbody');
               tableBody.innerHTML = '';
               data.forEach(count => {
                 const row = document.createElement('tr');
                 row.innerHTML = `
                   <td>${count.time}</td>
                   <td>${formatNumber(count.bees_in)}</td>
                   <td>${formatNumber(count.bees_out)}</td>
                   <td>${formatNumber(count.net_flow)}</td>
                   <td>${formatNumber(count.detected_bees)}</td>
                   <td>${formatNumber(count.avg_speed_px_per_frame, 2)}</td>
                   <td>${formatNumber(count.p95_speed_px_per_frame, 2)}</td>
                   <td>${formatNumber(count.stationary_bees_count)}</td>
                   <td>${formatNumber(count.bee_interactions)}</td>
                 `;
                 tableBody.insertBefore(row, tableBody.firstChild);
               });

               const latest = data[data.length - 1] || {};
               updateMetric('metric-incoming', latest.bees_in);
               updateMetric('metric-outgoing', latest.bees_out);
               updateMetric('metric-net-flow', latest.net_flow);
               updateMetric('metric-detected', latest.detected_bees);

               const labels = data.map(d => d.time);

               const beesInData = data.map(d => d.bees_in);
               const beesOutData = data.map(d => d.bees_out);
               const netFlowData = data.map(d => d.net_flow);

               const detectedBeesData = data.map(d => d.detected_bees);
               const stationaryBeesData = data.map(d => d.stationary_bees_count);
               const interactionsData = data.map(d => d.bee_interactions);

               const avgSpeedData = data.map(d => d.avg_speed_px_per_frame);
               const p95SpeedData = data.map(d => d.p95_speed_px_per_frame);

               function createOrUpdateChart(chartInstance, chartId, chartLabels, datasets) {
                 if (chartInstance) {
                   chartInstance.data.labels = chartLabels;
                   datasets.forEach((dataset, index) => {
                     chartInstance.data.datasets[index].data = dataset.data;
                   });
                   chartInstance.update();
                 } else {
                   const ctx = document.getElementById(chartId).getContext('2d');
                   chartInstance = new Chart(ctx, {
                     type: 'line',
                     data: {
                       labels: chartLabels,
                       datasets: datasets,
                     },
                     options: {
                       responsive: true,
                       maintainAspectRatio: false,
                       interaction: {
                         mode: 'index',
                         intersect: false,
                       },
                       plugins: {
                         legend: {
                           labels: {
                             boxWidth: 12,
                             font: { family: 'Open Sans' },
                           },
                         },
                       },
                       scales: {
                         y: {
                           beginAtZero: true,
                           grid: { color: '#ececec' },
                         },
                         x: {
                           grid: { display: false },
                         },
                       },
                     },
                   });
                 }
                 return chartInstance;
               }

               trafficChart = createOrUpdateChart(trafficChart, 'traffic-chart', labels, [
                 { label: 'Incoming Bees', data: beesInData, borderColor: 'rgb(75, 192, 192)', backgroundColor: 'rgba(75, 192, 192, 0.12)', tension: 0.1 },
                 { label: 'Outgoing Bees', data: beesOutData, borderColor: 'rgb(255, 99, 132)', backgroundColor: 'rgba(255, 99, 132, 0.12)', tension: 0.1 },
                 { label: 'Net Flow', data: netFlowData, borderColor: 'rgb(54, 162, 235)', backgroundColor: 'rgba(54, 162, 235, 0.12)', tension: 0.1 },
               ]);

               detectionChart = createOrUpdateChart(detectionChart, 'detection-chart', labels, [
                 { label: 'Detected Bees', data: detectedBeesData, borderColor: 'rgb(255, 206, 86)', backgroundColor: 'rgba(255, 206, 86, 0.12)', tension: 0.1 },
                 { label: 'Stationary Bees', data: stationaryBeesData, borderColor: 'rgb(153, 102, 255)', backgroundColor: 'rgba(153, 102, 255, 0.12)', tension: 0.1 },
                 { label: 'Interactions', data: interactionsData, borderColor: 'rgb(255, 99, 132)', backgroundColor: 'rgba(255, 99, 132, 0.12)', tension: 0.1 },
               ]);

               speedChart = createOrUpdateChart(speedChart, 'speed-chart', labels, [
                 { label: 'Avg Speed (px/frame)', data: avgSpeedData, borderColor: 'rgb(255, 159, 64)', backgroundColor: 'rgba(255, 159, 64, 0.12)', tension: 0.1 },
                 { label: 'P95 Speed (px/frame)', data: p95SpeedData, borderColor: 'rgb(75, 192, 75)', backgroundColor: 'rgba(75, 192, 75, 0.12)', tension: 0.1 },
               ]);
             });
         }
         setInterval(fetchBeeCounts, 10000);
         fetchBeeCounts();
       </script>
       <script>
         const hiveEntranceLabel = document.getElementById('hive-entrance-label');
         const previewStack = document.getElementById('preview-stack');
         const videoContainer = document.getElementById('video-container');
         let entrancePosition = '{{ entrance_position }}';

         function renderEntrancePosition() {
           const activeCountingMode = window.currentCountingMode || '{{ counting_mode }}';
           hiveEntranceLabel.classList.toggle('hidden-overlay', activeCountingMode !== 'line');
           if (entrancePosition === 'top') {
             hiveEntranceLabel.innerHTML = '&uarr; Hive Entrance &uarr;';
             previewStack.insertBefore(hiveEntranceLabel, videoContainer);
           } else {
             hiveEntranceLabel.innerHTML = '&darr; Hive Entrance &darr;';
             previewStack.insertBefore(hiveEntranceLabel, videoContainer.nextSibling);
           }
         }

         renderEntrancePosition();

         hiveEntranceLabel.addEventListener('click', () => {
           entrancePosition = entrancePosition === 'bottom' ? 'top' : 'bottom';
           renderEntrancePosition();
           fetch('/api/set_entrance_position', {
             method: 'POST',
             headers: {
               'Content-Type': 'application/json',
             },
             body: JSON.stringify({ position: entrancePosition }),
           });
         });
       </script>
       <script>
         const feedToggle = document.getElementById('feed-toggle');
         const videoFeedImg = document.getElementById('video-feed-img');
         const cameraStatusBanner = document.getElementById('camera-status-banner');
         const cameraStatusMessage = document.getElementById('camera-status-message');
         const cameraStatusDetail = document.getElementById('camera-status-detail');
         const liveFeedUrl = "{{ url_for('video_feed') }}";
         const yoloFeedUrl = "{{ url_for('video_feed_yolo') }}";

         feedToggle.addEventListener('change', () => {
           videoFeedImg.src = feedToggle.checked ? liveFeedUrl : yoloFeedUrl;
         });

         function renderCameraStatus(status) {
           const state = status.state || 'unknown';
           cameraStatusBanner.dataset.state = state;
           cameraStatusMessage.textContent = status.message || 'Camera status unavailable';
           cameraStatusDetail.textContent = status.detail || '';
           cameraStatusBanner.hidden = state === 'ok';
         }

         function fetchCameraStatus() {
           fetch('/api/camera_status')
             .then(response => response.json())
             .then(renderCameraStatus)
             .catch(() => renderCameraStatus({
               state: 'error',
               message: 'Unable to load camera status',
               detail: 'The local observer UI could not reach its status endpoint.',
             }));
         }

         setInterval(fetchCameraStatus, 5000);
         fetchCameraStatus();
       </script>
       <script>
         const detectionLine = document.getElementById('detection-line');
         const detectionRectangle = document.getElementById('detection-rectangle');
         const countingModeHint = document.getElementById('counting-mode-hint');
         const countingModeInputs = Array.from(document.querySelectorAll('input[name="counting-mode"]'));
         let countingMode = '{{ counting_mode }}';
         let detectionRectangleConfig = {{ detection_rectangle | tojson }};
         let dragState = null;
         const minRectangleCoefficient = 0.03;

         function clamp(value, min, max) {
           return Math.min(Math.max(value, min), max);
         }

         function getPointerCoefficient(event) {
           const rect = videoContainer.getBoundingClientRect();
           return {
             x: clamp((event.clientX - rect.left) / rect.width, 0, 1),
             y: clamp((event.clientY - rect.top) / rect.height, 0, 1),
           };
         }

         function normalizeRectangle(rectangle) {
           rectangle = rectangle || {};
           const width = clamp(Number(rectangle.width) || 0.5, minRectangleCoefficient, 1);
           const height = clamp(Number(rectangle.height) || 0.2, minRectangleCoefficient, 1);
           return {
             x: clamp(Number(rectangle.x) || 0, 0, 1 - width),
             y: clamp(Number(rectangle.y) || 0, 0, 1 - height),
             width,
             height,
           };
         }

         function renderDetectionRectangle() {
           detectionRectangleConfig = normalizeRectangle(detectionRectangleConfig);
           detectionRectangle.style.left = `${detectionRectangleConfig.x * 100}%`;
           detectionRectangle.style.top = `${detectionRectangleConfig.y * 100}%`;
           detectionRectangle.style.width = `${detectionRectangleConfig.width * 100}%`;
           detectionRectangle.style.height = `${detectionRectangleConfig.height * 100}%`;
         }

         function renderCountingBoundary() {
           window.currentCountingMode = countingMode;
           countingModeInputs.forEach(input => {
             input.checked = input.value === countingMode;
           });
           detectionLine.classList.toggle('hidden-overlay', countingMode !== 'line');
           detectionRectangle.classList.toggle('hidden-overlay', countingMode !== 'rectangle');
           renderEntrancePosition();
           countingModeHint.textContent = countingMode === 'rectangle'
             ? 'Drag the rectangle to move it. Drag a corner to resize the hive entrance area.'
             : 'Drag the red line to change the counting boundary.';
           renderDetectionRectangle();
         }

         function saveCountingMode() {
           fetch('/api/set_counting_mode', {
             method: 'POST',
             headers: {
               'Content-Type': 'application/json',
             },
             body: JSON.stringify({ mode: countingMode }),
           });
         }

         function saveDetectionRectangle() {
           detectionRectangleConfig = normalizeRectangle(detectionRectangleConfig);
           fetch('/api/set_detection_rectangle', {
             method: 'POST',
             headers: {
               'Content-Type': 'application/json',
             },
             body: JSON.stringify(detectionRectangleConfig),
           });
         }

         countingModeInputs.forEach(input => {
           input.addEventListener('change', () => {
             countingMode = input.value;
             renderCountingBoundary();
             saveCountingMode();
           });
         });

         detectionLine.addEventListener('mousedown', (event) => {
           dragState = { type: 'line' };
           event.preventDefault();
         });

         detectionRectangle.addEventListener('mousedown', (event) => {
           const pointer = getPointerCoefficient(event);
           const handle = event.target.dataset.handle;
           dragState = {
             type: handle ? 'rectangle-resize' : 'rectangle-move',
             handle,
             startPointer: pointer,
             startRectangle: { ...detectionRectangleConfig },
           };
           event.preventDefault();
           event.stopPropagation();
         });

         function updateLineFromPointer(event) {
           const pointer = getPointerCoefficient(event);
           detectionLine.style.top = `${pointer.y * 100}%`;
           return pointer.y;
         }

         function updateRectangleFromPointer(event) {
           const pointer = getPointerCoefficient(event);
           const start = dragState.startRectangle;

           if (dragState.type === 'rectangle-move') {
             const dx = pointer.x - dragState.startPointer.x;
             const dy = pointer.y - dragState.startPointer.y;
             detectionRectangleConfig = normalizeRectangle({
               ...start,
               x: start.x + dx,
               y: start.y + dy,
             });
           } else if (dragState.type === 'rectangle-resize') {
             let left = start.x;
             let top = start.y;
             let right = start.x + start.width;
             let bottom = start.y + start.height;

             if (dragState.handle.includes('w')) left = clamp(pointer.x, 0, right - minRectangleCoefficient);
             if (dragState.handle.includes('e')) right = clamp(pointer.x, left + minRectangleCoefficient, 1);
             if (dragState.handle.includes('n')) top = clamp(pointer.y, 0, bottom - minRectangleCoefficient);
             if (dragState.handle.includes('s')) bottom = clamp(pointer.y, top + minRectangleCoefficient, 1);

             detectionRectangleConfig = normalizeRectangle({
               x: left,
               y: top,
               width: right - left,
               height: bottom - top,
             });
           }
           renderDetectionRectangle();
         }

         document.addEventListener('mousemove', (event) => {
           if (!dragState) return;
           if (dragState.type === 'line') {
             updateLineFromPointer(event);
           } else {
             updateRectangleFromPointer(event);
           }
         });

         document.addEventListener('mouseup', (event) => {
           if (!dragState) return;
           const finishedDragType = dragState.type;
           if (finishedDragType === 'line') {
             const coefficient = updateLineFromPointer(event);
             fetch('/api/set_detection_line', {
               method: 'POST',
               headers: {
                 'Content-Type': 'application/json',
               },
               body: JSON.stringify({ coefficient: coefficient }),
             });
           } else {
             updateRectangleFromPointer(event);
             saveDetectionRectangle();
           }
           dragState = null;
         });

         renderCountingBoundary();

         const saveAppSettingsButtons = Array.from(document.querySelectorAll('.save-app-settings'));
         const appSettingsStatuses = Array.from(document.querySelectorAll('.app-settings-status'));

         function setAppSettingsStatus(message) {
           appSettingsStatuses.forEach(status => {
             status.textContent = message;
           });
         }

         saveAppSettingsButtons.forEach(button => {
           button.addEventListener('click', () => {
             const numberValue = (id) => Number(document.getElementById(id).value);
             const apiToken = document.getElementById('api_token').value;
             const telemetry = {
               hive_id: document.getElementById('hive_id').value,
               section_id: document.getElementById('section_id').value,
               base_url: document.getElementById('base_url').value,
               upload_path: document.getElementById('upload_path').value,
               upload_url: document.getElementById('upload_url').value,
               video_upload_url: document.getElementById('video_upload_url').value,
             };
             if (apiToken) {
               telemetry.api_token = apiToken;
             }

             fetch('/api/settings', {
               method: 'POST',
               headers: {
                 'Content-Type': 'application/json',
               },

               body: JSON.stringify({
                 telemetry,
                 night_mode: {
                   enabled: document.getElementById('night_mode_enabled').checked,
                   day_start_hour: numberValue('day_start_hour'),
                   day_end_hour: numberValue('day_end_hour'),
                 },
                 video: {
                   fps: numberValue('video_fps'),
                   width_px: numberValue('width_px'),
                   height_px: numberValue('height_px'),
                   detect_video_width: numberValue('detect_video_width'),
                   detect_video_height: numberValue('detect_video_height'),
                   video_chunk_length_sec: numberValue('video_chunk_length_sec'),
                   upload_max_fps: numberValue('upload_max_fps'),
                   bee_confidence_threshold: numberValue('bee_confidence_threshold'),
                   bee_max_detections: numberValue('bee_max_detections'),
                   auto_calibrate_fps: document.getElementById('auto_calibrate_fps').checked,
                   upload_videos_enabled: document.getElementById('upload_videos_enabled').checked,
                   pose_enabled: document.getElementById('pose_enabled').checked,
                 },
                 storage: {
                   videos_dir: document.getElementById('videos_dir').value,
                   telemetry_dir: document.getElementById('telemetry_dir').value,
                   runs_dir: document.getElementById('runs_dir').value,
                   video_retention_minutes: numberValue('video_retention_minutes'),
                   detect_video_retention_minutes: numberValue('detect_video_retention_minutes'),
                   telemetry_retention_days: numberValue('telemetry_retention_days'),
                   runs_retention_days: numberValue('runs_retention_days'),
                   min_free_disk_mb: numberValue('min_free_disk_mb'),
                   max_managed_storage_mb: numberValue('max_managed_storage_mb'),
                   delete_uploaded_videos: document.getElementById('delete_uploaded_videos').checked,
                 },
               }),
             })
               .then(response => response.json())
               .then(data => {
                 if (!data.success) throw new Error(data.error || 'Failed to save settings');
                 document.getElementById('api_token').value = '';
                 document.getElementById('api_token').placeholder = 'Configured';
                 setAppSettingsStatus('Saved');
               })
               .catch(error => {
                 setAppSettingsStatus(error.message);
               });
           });
         });

         const controls = document.querySelectorAll('.control input[type="range"]');
         controls.forEach(control => {
           control.addEventListener('input', (event) => {
             const valueSpan = document.getElementById(`${event.target.id}-value`);
             valueSpan.textContent = event.target.value;
           });
           control.addEventListener('change', (event) => {
             const property = event.target.name;
             const value = event.target.value;
             fetch('/api/set_camera_properties', {
               method: 'POST',
               headers: {
                 'Content-Type': 'application/json',
               },
               body: JSON.stringify({ [property]: value }),
             });
           });
         });
       </script>
     </body>
   </html>
   """
    raw_settings = load_raw_settings()
    telemetry_settings = get_telemetry_settings(raw_settings)
    night_mode_settings = get_night_mode_settings(raw_settings)
    video_settings = get_video_settings(raw_settings)
    storage_settings = get_storage_settings(raw_settings)
    return render_template_string(
        html,
        detection_line_coefficient=detection_line_coefficient,
        detection_rectangle=detection_rectangle,
        counting_mode=counting_mode,
        camera_properties=camera_properties,
        entrance_position=entrance_position,
        telemetry_settings=telemetry_settings,
        night_mode_settings=night_mode_settings,
        video_settings=video_settings,
        storage_settings=storage_settings,
        api_token_configured=has_effective_api_token(raw_settings),
    )

@app.route("/api/set_camera_properties", methods=['POST'])
def set_camera_properties():
    global camera_properties, camera_instance
    data = request.get_json()
    with camera_lock:
        for key, value in data.items():
            if key in camera_properties:
                camera_properties[key] = int(value)
        if camera_instance:
            # This function will be created in cameras.py
            from src.cameras import apply_camera_properties
            apply_camera_properties(camera_instance, camera_properties)
    save_settings()
    return jsonify(success=True)

@app.route("/video_feed")
def video_feed():
    return Response(generate_frames(lambda: video_frame),
                    mimetype="multipart/x-mixed-replace; boundary=frame")

@app.route("/video_feed_yolo")
def video_feed_yolo():
    return Response(generate_frames(lambda: yolo_frame),
                    mimetype="multipart/x-mixed-replace; boundary=frame")

@app.route("/api/camera_status")
def camera_status_api():
    return jsonify(get_camera_status())


@app.route("/api/bee_counts")
def bee_counts():
    with bee_counts_history_lock:
        prune_bee_counts_history_locked()
        return jsonify(list(bee_counts_history))


@app.route("/api/videos")
def videos():
    return jsonify(list_recorded_videos())


@app.route("/api/videos/<path:filename>", methods=['DELETE'])
def delete_video(filename):
    try:
        deleted = delete_recorded_video(filename)
    except ValueError:
        abort(404)
    except OSError as error:
        return jsonify(success=False, error=str(error)), 500

    if not deleted:
        abort(404)

    return jsonify(success=True, deleted=filename)


@app.route("/api/videos", methods=['DELETE'])
def delete_videos():
    deleted_count, errors = delete_all_recorded_videos()
    status_code = 207 if errors else 200
    return jsonify(success=not errors, deleted_count=deleted_count, errors=errors), status_code


@app.route("/local_videos/<path:filename>")
def local_video(filename):
    try:
        source_path = get_recorded_video_path(filename)
    except ValueError:
        abort(404)

    if not os.path.isfile(source_path):
        abort(404)

    playback_path = get_browser_playback_video_path(source_path)
    return send_file(playback_path, mimetype=get_video_mimetype(playback_path), conditional=True, download_name=filename)


@app.route("/api/set_entrance_position", methods=['POST'])
def set_entrance_position():
    global entrance_position
    data = request.get_json()
    entrance_position = data['position']
    save_settings()
    return jsonify(success=True)

@app.route("/api/set_counting_mode", methods=['POST'])
def set_counting_mode():
    global counting_mode
    data = request.get_json() or {}
    mode = data.get('mode')
    if mode not in {'line', 'rectangle'}:
        return jsonify(success=False, error="Counting mode must be 'line' or 'rectangle'"), 400
    counting_mode = mode
    save_settings()
    return jsonify(success=True)


@app.route("/api/set_detection_rectangle", methods=['POST'])
def set_detection_rectangle():
    global detection_rectangle
    data = request.get_json() or {}
    try:
        detection_rectangle = normalize_detection_rectangle(data)
    except (TypeError, ValueError) as error:
        return jsonify(success=False, error=str(error)), 400
    save_settings()
    return jsonify(success=True)


@app.route("/api/set_detection_line", methods=['POST'])
def set_detection_line():
    global detection_line_coefficient
    data = request.get_json()
    detection_line_coefficient = data['coefficient']
    save_settings()
    return jsonify(success=True)


@app.route("/api/settings", methods=['POST'])
def set_app_settings():
    data = request.get_json() or {}
    raw_settings = load_raw_settings()
    settings = merge_settings(raw_settings)

    telemetry_payload = data.get("telemetry", {})
    if isinstance(telemetry_payload, dict):
        allowed_telemetry_keys = {
            "api_token",
            "hive_id",
            "section_id",
            "base_url",
            "upload_path",
            "upload_url",
            "dir",
            "video_upload_url",
        }
        for key, value in telemetry_payload.items():
            if key not in allowed_telemetry_keys:
                continue
            if key == "api_token" and value == "":
                continue
            settings["telemetry"][key] = str(value).strip()

    night_mode_payload = data.get("night_mode", {})
    if isinstance(night_mode_payload, dict):
        if "enabled" in night_mode_payload:
            settings["night_mode"]["enabled"] = bool(night_mode_payload["enabled"])
        for key in ("day_start_hour", "day_end_hour"):
            if key not in night_mode_payload:
                continue
            try:
                hour = int(night_mode_payload[key])
            except (TypeError, ValueError):
                return jsonify(success=False, error=f"{key} must be an integer from 0 to 23"), 400
            if hour < 0 or hour > 23:
                return jsonify(success=False, error=f"{key} must be from 0 to 23"), 400
            settings["night_mode"][key] = hour

    video_payload = data.get("video", {})
    if isinstance(video_payload, dict):
        allowed_video_ints = {
            "fps": (1, 120),
            "width_px": (160, 3840),
            "height_px": (120, 2160),
            "detect_video_width": (160, 3840),
            "detect_video_height": (120, 2160),
            "video_chunk_length_sec": (5, 600),
            "upload_max_fps": (0, 120),
            "bee_max_detections": (1, 5000),
        }
        for key, (min_value, max_value) in allowed_video_ints.items():
            if key not in video_payload:
                continue
            try:
                value = int(video_payload[key])
            except (TypeError, ValueError):
                return jsonify(success=False, error=f"{key} must be an integer"), 400
            if value < min_value or value > max_value:
                return jsonify(success=False, error=f"{key} must be from {min_value} to {max_value}"), 400
            settings["video"][key] = value

        allowed_video_floats = {
            "bee_confidence_threshold": (0.0, 1.0),
        }
        for key, (min_value, max_value) in allowed_video_floats.items():
            if key not in video_payload:
                continue
            try:
                value = float(video_payload[key])
            except (TypeError, ValueError):
                return jsonify(success=False, error=f"{key} must be a number"), 400
            if value < min_value or value > max_value:
                return jsonify(success=False, error=f"{key} must be from {min_value} to {max_value}"), 400
            settings["video"][key] = value

        for key in ("auto_calibrate_fps", "upload_videos_enabled", "pose_enabled"):
            if key in video_payload:
                settings["video"][key] = bool(video_payload[key])

    storage_payload = data.get("storage", {})
    if isinstance(storage_payload, dict):
        allowed_storage_text = {"videos_dir", "telemetry_dir", "runs_dir"}
        for key in allowed_storage_text:
            if key in storage_payload:
                settings["storage"][key] = str(storage_payload[key]).strip() or DEFAULT_STORAGE_SETTINGS[key]

        allowed_storage_ints = {
            "video_retention_minutes": 1,
            "detect_video_retention_minutes": 1,
            "telemetry_retention_days": 1,
            "runs_retention_days": 1,
            "min_free_disk_mb": 0,
            "max_managed_storage_mb": 0,
        }
        for key, min_value in allowed_storage_ints.items():
            if key not in storage_payload:
                continue
            try:
                value = int(storage_payload[key])
            except (TypeError, ValueError):
                return jsonify(success=False, error=f"{key} must be an integer"), 400
            if value < min_value:
                return jsonify(success=False, error=f"{key} must be at least {min_value}"), 400
            settings["storage"][key] = value
        if "delete_uploaded_videos" in storage_payload:
            settings["storage"]["delete_uploaded_videos"] = bool(storage_payload["delete_uploaded_videos"])
    save_settings_file(settings)
    load_settings()
    storage_manager.cleanup_storage()
    return jsonify(success=True)

def frame_capture_thread(camera, video_queue, ai_queue):
    """Optimized frame capture thread with better performance."""
    global capture_thread_running
    print("🚀 Starting frame capture thread...")
    frame_count = 0
    total_read_time = 0
    failed_reads = 0
    first_failed_read_at = None

    while capture_thread_running:
        start_read_time = time.monotonic()
        ret, frame = camera.read()
        read_duration = time.monotonic() - start_read_time
        total_read_time += read_duration
        frame_count += 1

        if frame_count % 100 == 0:
            avg_read_time = total_read_time / 100
            print(f"📸 Avg frame read time (last 100 frames): {avg_read_time:.4f}s")
            if failed_reads > 0:
                print(f"⚠️ Failed reads in last 100 frames: {failed_reads}")
                failed_reads = 0
            total_read_time = 0

        if ret and frame is not None:
            first_failed_read_at = None
            status = get_camera_status()
            if status.get("state") != "ok":
                set_camera_status("ok", "Camera connected", "Live frames are being captured.")
            capture_time = time.monotonic()
            
            # Try to put frame in video queue (non-blocking)
            try:
                video_queue.put((frame.copy(), capture_time), block=False)
            except queue.Full:
                # Drop oldest frame and add new one
                try:
                    video_queue.get_nowait()
                    video_queue.put((frame.copy(), capture_time), block=False)
                except queue.Empty:
                    pass
            
            # Try to put frame in AI queue (non-blocking)
            try:
                ai_queue.put((frame.copy(), capture_time), block=False)
            except queue.Full:
                # Drop oldest frame and add new one
                try:
                    ai_queue.get_nowait()
                    ai_queue.put((frame.copy(), capture_time), block=False)
                except queue.Empty:
                    pass
        else:
            failed_reads += 1
            if first_failed_read_at is None:
                first_failed_read_at = time.monotonic()
            failed_for = time.monotonic() - first_failed_read_at
            if failed_for >= CAMERA_READ_FAILURE_TIMEOUT_SECONDS:
                set_camera_status(
                    "read_error",
                    "Camera is connected but no frames are arriving",
                    "Check USB bandwidth, camera power, and whether another process is using the device.",
                )
            # Wait briefly to avoid busy-looping on unplugged or stalled devices.
            time.sleep(0.05)
            
    print("🛑 Stopping frame capture thread...")

def video_writer_thread(video_queue, writer_fps, target_width, target_height):
    while capture_thread_running:
        if not is_day_time():
            print("🌙 Night time, skipping video recording. Waiting for day time...")
            while not video_queue.empty():
                try:
                    video_queue.get_nowait()
                except queue.Empty:
                    break
            time.sleep(1)
            continue

        timestamp = int(datetime.datetime.now().timestamp())
        videos_dir = get_storage_settings().get("videos_dir", "./videos")
        os.makedirs(videos_dir, exist_ok=True)
        output_file = os.path.join(videos_dir, f'{timestamp}.mp4')

        out = VideoWriterFactory.create_writer(output_file, writer_fps, (target_width, target_height))
        if not out:
            break

        video_chunk_length = int(get_video_settings().get("video_chunk_length_sec", 20))
        
        print(f"🎥 Recording a {video_chunk_length} second video at a target of {writer_fps:.2f} FPS...")

        start_time = time.monotonic()
        frames_written = 0
        total_write_time = 0
        aborted_for_night = False
        while (time.monotonic() - start_time) < video_chunk_length:
            if not is_day_time():
                print("🌙 Night mode enabled during recording, stopping current video chunk.")
                aborted_for_night = True
                while not video_queue.empty():
                    try:
                        video_queue.get_nowait()
                    except queue.Empty:
                        break
                break
            try:
                # Use a short timeout to remain responsive to the capture_thread_running flag
                frame, capture_time = video_queue.get(timeout=1)
                resized_frame = cv2.resize(frame, (target_width, target_height))
                
                start_write_time = time.monotonic()
                out.write(resized_frame)
                write_duration = time.monotonic() - start_write_time
                total_write_time += write_duration

                frames_written += 1
            except queue.Empty:
                # If the queue is empty, just continue the loop until the time is up
                if not capture_thread_running:
                    break
                continue
        
        out.release()
        if aborted_for_night:
            try:
                os.remove(output_file)
            except OSError:
                pass
            continue

        actual_duration = time.monotonic() - start_time
        avg_write_time = total_write_time / frames_written if frames_written > 0 else 0
        print(f"💾 Video saved to {output_file} ({frames_written} frames, {actual_duration:.2f}s duration, avg write time: {avg_write_time:.4f}s)")

def processing_thread(ai_queue, writer_fps, target_width, target_height, detect_video_width, detect_video_height):
    global video_frame, yolo_frame
    # Lives across chunks so that a contact spanning two chunks is counted once.
    head_contact_tracker = HeadContactTracker()
    pose_failed = False
    while capture_thread_running:
        if not is_day_time():
            print("🌙 Night time, skipping AI processing. Waiting for day time...")
            try:
                frame, _ = ai_queue.get(timeout=1)
                overlay_text = "Processing paused during night time"
                font = cv2.FONT_HERSHEY_SIMPLEX
                font_scale = 1
                font_thickness = 2
                text_size = cv2.getTextSize(overlay_text, font, font_scale, font_thickness)[0]
                text_x = (frame.shape[1] - text_size[0]) // 2
                text_y = (frame.shape[0] + text_size[1]) // 2
                cv2.putText(frame, overlay_text, (text_x, text_y), font, font_scale, (0, 0, 255), font_thickness)
                
                with frame_lock:
                    video_frame = frame.copy()
                    yolo_frame = frame.copy()
            except queue.Empty:
                pass
            time.sleep(1)
            continue

        timestamp = int(datetime.datetime.now().timestamp())
        videos_dir = get_storage_settings().get("videos_dir", "./videos")
        os.makedirs(videos_dir, exist_ok=True)
        detections_video_file = os.path.join(videos_dir, f'{timestamp}_detect.mp4')

        video_settings = get_video_settings()
        video_chunk_length = int(video_settings.get("video_chunk_length_sec", 20))
        
        # We'll process as many frames as we can in the chunk duration
        frames_for_counting = []
        total_inference_time = 0
        frames_processed = 0
        total_interactions = 0
        total_pose_time = 0
        pose_frames = 0
        aborted_for_night = False
        start_time = time.time()
        while (time.time() - start_time) < video_chunk_length:
            if not is_day_time():
                print("🌙 Night mode enabled during AI processing, stopping current detection chunk.")
                aborted_for_night = True
                break
            try:
                frame, capture_time = ai_queue.get(timeout=1)
            except queue.Empty:
                # If the queue is empty, we can wait a bit for new frames
                continue
            
            detection_runtime_settings = get_detection_runtime_settings()
            start_inference_time = time.monotonic()
            try:
                results = model.track(
                    frame,
                    persist=True,
                    conf=detection_runtime_settings["bee_confidence_threshold"],
                    max_det=detection_runtime_settings["bee_max_detections"],
                )
            except Exception as error:
                print(f"❌ AI processing failed: {error}")
                set_camera_status(
                    "error",
                    "AI processing failed",
                    "Preview remains available, but detection is paused. Check CUDA/PyTorch compatibility in service logs.",
                )
                error_frame = put_camera_status_overlay(
                    frame.copy(),
                    "AI processing failed",
                    "Check CUDA/PyTorch compatibility in service logs.",
                )
                with frame_lock:
                    video_frame = frame.copy()
                    yolo_frame = error_frame
                time.sleep(5)
            inference_duration = time.monotonic() - start_inference_time
            inference_duration = time.monotonic() - start_inference_time
            total_inference_time += inference_duration
            frames_processed += 1

            boxes = results[0].boxes
            annotated_frame = draw_detection_rectangles(frame, boxes)

            # Interaction detection is still used for metrics, but markers are not drawn in the preview.
            if boxes.is_track and len(boxes.xyxy) > 1:
                coords = np.array([((box[0] + box[2]) / 2, (box[1] + box[3]) / 2) for box in boxes.xyxy.cpu()])
                dist_matrix = squareform(pdist(coords))
                close_pairs = np.argwhere((dist_matrix > 0) & (dist_matrix < 40)) # 40px threshold
                
                for i, j in close_pairs:
                    if i < j:
                        total_interactions += 1

            # Keep track history for derived metrics and draw compact movement trails.
            if boxes.is_track:
                for box, track_id in zip(boxes.xyxy.cpu(), boxes.id.int().cpu().tolist()):
                    bbox_center = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
                    track = track_history[track_id]
                    track.append((float(bbox_center[0]), float(bbox_center[1])))
                    if len(track) > 30:
                        track.pop(0)
                    draw_tracking_trail(annotated_frame, track, track_id)

            if detection_runtime_settings["pose_enabled"] and not pose_failed:
                try:
                    start_pose_time = time.monotonic()
                    track_ids = boxes.id.int().cpu().tolist() if boxes.is_track else []
                    poses = pose_estimator.estimate(frame, boxes.xyxy.cpu().numpy() if track_ids else [])
                    pairs = head_contact_tracker.update(capture_time, track_ids, poses)
                    total_pose_time += time.monotonic() - start_pose_time
                    pose_frames += 1
                    touching = {track_id for pair in pairs for track_id in pair}
                    draw_poses(annotated_frame, poses, {i for i, track_id in enumerate(track_ids) if track_id in touching})
                except Exception as error:
                    # Pose is an extra; counting must keep working without it.
                    pose_failed = True
                    print(f"❌ Pose estimation failed and is off until restart: {error}")

            with frame_lock:
                video_frame = frame.copy()
                yolo_frame = annotated_frame.copy()

            frames_for_counting.append((annotated_frame, results, capture_time))

        if aborted_for_night or not frames_for_counting:
            if aborted_for_night:
                print("🌙 Detection chunk discarded because night mode is active.")
            else:
                print("⚠️ No frames processed in this detection chunk; skipping telemetry.")
            continue

        actual_duration = time.time() - start_time
        avg_inference_time = total_inference_time / frames_processed if frames_processed > 0 else 0
        print(f"🧠 Avg inference time (last chunk): {avg_inference_time:.4f}s")

        pose_metrics = None
        if pose_frames:
            pose_metrics = head_contact_tracker.collect()
            print(f"🦴 Avg pose time (last chunk): {total_pose_time / pose_frames:.4f}s, {pose_metrics}")

        start_time_utc = datetime.datetime.utcnow()

        def upload_detect_file(file_path, metrics_data, start_time_utc=start_time_utc):
            append_bee_count(metrics_data)
            
            if metrics_data["bees_in"] > 0 or metrics_data["bees_out"] > 0 or metrics_data["detected_bees"] > 0:
                print(f"☁️ Uploading debug file: {file_path}")
                # The original `output_file` is not available in this thread.
                # We pass the detections file path for both arguments to prevent a crash.
                upload_file_async(file_path, file_path, start_time_utc)
            else:
                print("🤫 No detections in this chunk, skipping upload")

        detect_video_fps = len(frames_for_counting) / actual_duration if actual_duration > 0 else writer_fps
        video_settings = get_video_settings()
        upload_max_fps = int(video_settings.get("upload_max_fps", 0) or 0)
        output_video_fps = detect_video_fps
        video_frame_stride = 1
        if upload_max_fps > 0 and detect_video_fps > upload_max_fps:
            video_frame_stride = max(1, round(detect_video_fps / upload_max_fps))
            output_video_fps = detect_video_fps / video_frame_stride
        print(f"📹 Writing detections video with {output_video_fps:.2f} FPS (source {detect_video_fps:.2f} FPS, stride {video_frame_stride})")
        detections_video_writer = VideoWriterFactory.create_writer(detections_video_file, output_video_fps, (detect_video_width, detect_video_height))
        
        count_bees_from_frames_async(
            frames_for_counting,
            total_interactions,
            output_video_path=detections_video_file,
            on_complete=upload_detect_file,
            detection_line_coefficient=detection_line_coefficient,
            video_writer=detections_video_writer,
            writer_fps=output_video_fps,
            frame_shape=(detect_video_height, detect_video_width),
            entrance_position=entrance_position,
            video_frame_stride=video_frame_stride,
            counting_mode=counting_mode,
            detection_rectangle=detection_rectangle,
            extra_metrics=pose_metrics,
        )
        delete_old_mp4_files()

def warm_up_camera(camera, num_frames=10):
    """Reads and discards a number of frames to allow camera to stabilize."""
    print("📷 Warming up camera...")
    for _ in range(num_frames):
        ret, _ = camera.read()
        if not ret:
            print("⚠️ Could not read from camera during warmup.")
            return False
    print("✅ Camera warm-up successful.")
    return True

def measure_actual_fps(camera, target_width, target_height, duration_sec=5):
    """Measures the actual frames per second of the camera."""
    camera.set(cv2.CAP_PROP_FRAME_WIDTH, target_width)
    camera.set(cv2.CAP_PROP_FRAME_HEIGHT, target_height)

    calib_width = int(camera.get(cv2.CAP_PROP_FRAME_WIDTH))
    calib_height = int(camera.get(cv2.CAP_PROP_FRAME_HEIGHT))
    print(f"Calibrating camera FPS over {duration_sec} seconds at {calib_width}x{calib_height} resolution...")
    
    if not warm_up_camera(camera):
        return 0

    frame_count = 0
    start_time = time.time()
    while (time.time() - start_time) < duration_sec:
        ret, _ = camera.read()
        if not ret:
            break
        frame_count += 1

    end_time = time.time()
    actual_duration = end_time - start_time
    if actual_duration == 0:
        print("⚠️ Calibration failed: duration was zero.")
        return 0

    fps = frame_count / actual_duration
    print(f"✅ Calibration successful: {fps:.2f} FPS")
    return fps

def startObserverClient():
    global capture_thread_running, camera_instance
    load_settings()
    video_settings = get_video_settings()
    storage_manager.ensure_managed_directories()
    storage_manager.cleanup_storage()
    load_recent_bee_counts_history()

    FPS = int(video_settings.get("fps", 30))
    WIDTH_PX = int(video_settings.get("width_px", 640))
    HEIGHT_PX = int(video_settings.get("height_px", 480))
    DETECT_VIDEO_WIDTH = int(video_settings.get("detect_video_width", 320))
    DETECT_VIDEO_HEIGHT = int(video_settings.get("detect_video_height", 240))
    target_width = WIDTH_PX
    target_height = HEIGHT_PX

    print(f"🖥️ Running on {platform.system()}")
    while not shutdown_requested.is_set():
        camera = None
        cap_thread = None
        writer_thread = None
        proc_thread = None
        capture_thread_running = False
        set_camera_status("starting", "Looking for camera", "Checking configured and available camera devices.")

        available_cameras = list_available_cameras()
        print(f"📷 Available cameras: {available_cameras}")

        camera_config = get_default_camera_config()
        device = camera_config["device"]
        backend = camera_config["backend"]
        
        if available_cameras and device not in available_cameras:
            device = available_cameras[0]
            print(f"⚠️ Default camera not available, using: {device}")

        with camera_lock:
            camera_instance = initialize_camera(device, backend, target_width, target_height, FPS, camera_properties)
            camera = camera_instance

        if not camera or not camera.isOpened():
            detail = f"Configured device {device} is not available. Connect USB/camera and the observer will retry in {CAMERA_RETRY_INTERVAL_SECONDS}s."
            print(f"❌ Failed to open any camera. {detail}")
            set_camera_status("missing", "Camera not found", detail)
            with camera_lock:
                camera_instance = None
            if camera:
                camera.release()
            shutdown_requested.wait(CAMERA_RETRY_INTERVAL_SECONDS)
            continue
        
        print(f"🎯 Using resolution: {target_width}x{target_height}")
        set_camera_status("starting", "Camera connected", "Calibrating frame rate before live processing starts.")

        if video_settings.get("auto_calibrate_fps", True):
            # Calibrate at the target resolution to get the true sustainable FPS.
            writer_fps = measure_actual_fps(camera, target_width, target_height)
            if writer_fps < 1:
                print(f"⚠️ FPS calibration failed. Falling back to requested FPS: {FPS}")
                writer_fps = FPS
        else:
            writer_fps = FPS

        # Optimize queue sizes for better performance and lower memory usage.
        # Smaller queues reduce latency and avoid unbounded memory usage when processing lags.
        video_queue = queue.Queue(maxsize=max(10, int(writer_fps * 1.5)))
        ai_queue = queue.Queue(maxsize=max(10, int(writer_fps * 1.5)))

        capture_thread_running = True
        cap_thread = threading.Thread(target=frame_capture_thread, args=(camera, video_queue, ai_queue))
        cap_thread.daemon = True
        cap_thread.start()

        writer_thread = threading.Thread(target=video_writer_thread, args=(video_queue, writer_fps, target_width, target_height))
        writer_thread.daemon = True
        writer_thread.start()

        proc_thread = threading.Thread(target=processing_thread, args=(ai_queue, writer_fps, target_width, target_height, DETECT_VIDEO_WIDTH, DETECT_VIDEO_HEIGHT))
        proc_thread.daemon = True
        proc_thread.start()

        observer_failed = False

        try:
            while not shutdown_requested.is_set():
                if not cap_thread.is_alive() or not writer_thread.is_alive() or not proc_thread.is_alive():
                    observer_failed = True
                    print("Observer worker thread stopped unexpectedly; cleaning up before restart.")
                    break
                time.sleep(1)
        except KeyboardInterrupt:
            print("🛑 Recording and uploading stopped by user")
            request_shutdown()
            break
        finally:
            print("Cleaning up resources...")
            shutdown_was_requested = shutdown_requested.is_set()
            request_shutdown()

            for thread_name, thread in (
                ("capture", cap_thread),
                ("writer", writer_thread),
                ("processing", proc_thread),
            ):
                if thread and thread.is_alive():
                    thread.join(timeout=10)
                if thread and thread.is_alive():
                    print(f"Timed out waiting for {thread_name} thread to stop.")

            cleanup_observer_runtime(camera)

            if observer_failed and not shutdown_was_requested:
                print("Exiting after observer worker failure so Docker can restart the container.")
                os._exit(1)

        if shutdown_requested.is_set():
            break

        set_camera_status(
            "missing",
            "Camera processing stopped",
            f"Observer worker stopped and will retry in {CAMERA_RETRY_INTERVAL_SECONDS}s unless the service is shutting down.",
        )
        shutdown_requested.wait(CAMERA_RETRY_INTERVAL_SECONDS)


def run_observer_client():
    try:
        startObserverClient()
    except Exception:
        logging.exception("Observer client crashed; exiting so Docker can restart the container.")
        request_shutdown()
        os._exit(1)


def save_settings():
    raw_settings = load_raw_settings()
    settings = merge_settings(raw_settings)
    settings["camera_properties"] = camera_properties
    settings["detection_line_coefficient"] = detection_line_coefficient
    settings["counting_mode"] = counting_mode
    settings["detection_rectangle"] = detection_rectangle
    settings["entrance_position"] = entrance_position
    save_settings_file(settings)

def load_settings():
    global camera_properties, detection_line_coefficient, counting_mode, detection_rectangle, entrance_position
    raw_settings = load_raw_settings()
    settings = merge_settings(raw_settings)
    camera_properties.update(settings.get("camera_properties", camera_properties))
    detection_line_coefficient = settings.get("detection_line_coefficient", detection_line_coefficient)
    counting_mode = settings.get("counting_mode", counting_mode)
    detection_rectangle = normalize_detection_rectangle(settings.get("detection_rectangle", detection_rectangle))
    entrance_position = settings.get("entrance_position", entrance_position)

    if not raw_settings:
        save_settings()

if __name__ == '__main__':
    signal.signal(signal.SIGTERM, handle_shutdown_signal)
    signal.signal(signal.SIGINT, handle_shutdown_signal)
    atexit.register(cleanup_observer_runtime)

    observer_thread = threading.Thread(target=run_observer_client)
    observer_thread.daemon = True
    observer_thread.start()

    live_control_thread = threading.Thread(
        target=start_live_command_loop,
        args=(shutdown_requested, get_live_control_status, get_live_frame_jpeg_bytes),
    )
    live_control_thread.daemon = True
    live_control_thread.start()
    from waitress import serve
    print("🚀 --- Starting web server on http://0.0.0.0:3030 ---")
    try:
        serve(app, host="0.0.0.0", port=3030)
    finally:
        request_shutdown()
        observer_thread.join(timeout=45)
        if observer_thread.is_alive():
            print("Timed out waiting for observer thread to stop.")
        live_control_thread.join(timeout=15)
        if live_control_thread.is_alive():
            print("Timed out waiting for live control thread to stop.")
        cleanup_observer_runtime()
