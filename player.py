import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from flask import Flask, abort, render_template_string, send_from_directory, url_for

from database import get_user

PUBLIC_PLAYER_BASE_URL = "https://the-daily-brief-production.up.railway.app"
AUDIO_MAX_AGE_SECONDS = 86400
PRODUCTION_AUDIO_DIR = Path("/data/audio")
LOCAL_AUDIO_DIR = Path("~/ClaudeWorkspace/audio-briefing/output").expanduser()

app = Flask(__name__)
_server_started = False
_server_lock = threading.Lock()

PLAYER_TEMPLATE = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <meta name="theme-color" content="#0b0f14" />
  <title>Your Daily Brief</title>
  <style>
    :root {
      --bg: #0b0f14;
      --card: #141b24;
      --card-edge: rgba(139, 157, 184, 0.25);
      --text: #f4f7ff;
      --muted: #95a5bd;
      --accent: #63d0ff;
      --accent-strong: #34beff;
      --accent-fade: rgba(99, 208, 255, 0.14);
      --danger: #ff8d8d;
    }
    * {
      box-sizing: border-box;
      -webkit-tap-highlight-color: transparent;
    }
    html, body {
      margin: 0;
      background: radial-gradient(circle at top, #1a2635 0%, var(--bg) 56%);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      min-height: 100%;
    }
    body {
      min-height: 100dvh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: max(16px, env(safe-area-inset-top)) 16px max(16px, env(safe-area-inset-bottom));
    }
    .card {
      width: min(640px, 100%);
      border: 1px solid var(--card-edge);
      background: linear-gradient(160deg, rgba(255, 255, 255, 0.03), rgba(255, 255, 255, 0.01)) var(--card);
      border-radius: 22px;
      padding: 22px 18px;
      box-shadow: 0 22px 65px rgba(0, 0, 0, 0.45);
    }
    .title {
      margin: 0;
      font-size: 2rem;
      line-height: 1.1;
      letter-spacing: -0.02em;
    }
    .date {
      margin: 8px 0 0;
      color: var(--muted);
      font-size: 1rem;
    }
    .status {
      margin: 22px 0 0;
      background: rgba(255, 255, 255, 0.03);
      border: 1px solid rgba(255, 255, 255, 0.08);
      border-radius: 14px;
      padding: 16px;
      color: var(--text);
      font-size: 1rem;
      line-height: 1.5;
    }
    .status.empty {
      border-color: rgba(255, 141, 141, 0.35);
      color: #ffe5e5;
      background: rgba(255, 141, 141, 0.09);
    }
    .player {
      margin-top: 22px;
      display: grid;
      gap: 14px;
    }
    .play-btn {
      width: 100%;
      border: 0;
      border-radius: 16px;
      min-height: 68px;
      background: linear-gradient(160deg, var(--accent), var(--accent-strong));
      color: #031a24;
      font-size: 1.35rem;
      font-weight: 700;
      letter-spacing: 0.01em;
      cursor: pointer;
    }
    .play-btn:active {
      transform: translateY(1px) scale(0.998);
    }
    .timeline {
      display: grid;
      gap: 8px;
    }
    .range-wrap {
      background: rgba(255, 255, 255, 0.03);
      border: 1px solid rgba(255, 255, 255, 0.08);
      border-radius: 999px;
      padding: 5px 10px;
    }
    input[type="range"] {
      width: 100%;
      margin: 0;
      accent-color: var(--accent);
      height: 28px;
      cursor: pointer;
    }
    .time-row {
      display: flex;
      justify-content: space-between;
      color: var(--muted);
      font-variant-numeric: tabular-nums;
      font-size: 0.96rem;
      padding: 0 2px;
    }
    .duration {
      margin: 0;
      color: var(--muted);
      font-size: 0.95rem;
    }
    .speeds {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 10px;
    }
    .speed-btn {
      min-height: 50px;
      border-radius: 12px;
      border: 1px solid rgba(255, 255, 255, 0.14);
      background: rgba(255, 255, 255, 0.04);
      color: var(--text);
      font-size: 1rem;
      font-weight: 600;
      cursor: pointer;
    }
    .speed-btn.active {
      border-color: var(--accent);
      background: var(--accent-fade);
      color: #b8ecff;
    }
    .hint {
      margin: 4px 2px 0;
      color: var(--muted);
      font-size: 0.84rem;
      line-height: 1.4;
    }
    @media (min-width: 700px) {
      .card {
        padding: 26px;
      }
      .title {
        font-size: 2.2rem;
      }
    }
  </style>
</head>
<body>
  <main class="card">
    <h1 class="title">Your Daily Brief</h1>
    <p class="date">{{ date_text }}</p>

    {% if audio_url %}
    <audio id="brief-audio" preload="metadata">
      <source src="{{ audio_url }}" type="audio/mpeg" />
    </audio>
    <section class="player" aria-label="Audio player">
      <button class="play-btn" id="play-toggle" type="button" aria-label="Play or pause">Play</button>
      <div class="timeline">
        <div class="range-wrap">
          <input id="seek" type="range" min="0" max="0" value="0" step="1" aria-label="Seek" />
        </div>
        <div class="time-row">
          <span id="current-time">00:00</span>
          <span id="total-time">00:00</span>
        </div>
      </div>
      <p class="duration">Duration: <strong id="duration-display">--:--</strong></p>
      <div class="speeds" role="group" aria-label="Playback speed">
        <button class="speed-btn active" type="button" data-speed="1">1x</button>
        <button class="speed-btn" type="button" data-speed="1.25">1.25x</button>
        <button class="speed-btn" type="button" data-speed="1.5">1.5x</button>
        <button class="speed-btn" type="button" data-speed="2">2x</button>
      </div>
      <p class="hint">Tip: Keep this page open while listening for uninterrupted playback.</p>
    </section>
    {% else %}
    <p class="status empty">{{ no_brief_message }}</p>
    {% endif %}
  </main>

  <script>
    (function () {
      var audio = document.getElementById("brief-audio");
      if (!audio) return;

      var playToggle = document.getElementById("play-toggle");
      var seek = document.getElementById("seek");
      var currentTimeEl = document.getElementById("current-time");
      var totalTimeEl = document.getElementById("total-time");
      var durationEl = document.getElementById("duration-display");
      var speedButtons = document.querySelectorAll(".speed-btn");
      var wakeLock = null;

      function formatTime(seconds) {
        if (!Number.isFinite(seconds) || seconds < 0) return "00:00";
        var total = Math.floor(seconds);
        var mins = Math.floor(total / 60);
        var secs = total % 60;
        return String(mins).padStart(2, "0") + ":" + String(secs).padStart(2, "0");
      }

      async function requestWakeLock() {
        if (!("wakeLock" in navigator)) return;
        try {
          wakeLock = await navigator.wakeLock.request("screen");
        } catch (error) {
          wakeLock = null;
        }
      }

      async function releaseWakeLock() {
        if (!wakeLock) return;
        try {
          await wakeLock.release();
        } catch (error) {}
        wakeLock = null;
      }

      function updatePlayState() {
        playToggle.textContent = audio.paused ? "Play" : "Pause";
      }

      playToggle.addEventListener("click", function () {
        if (audio.paused) {
          audio.play();
          requestWakeLock();
        } else {
          audio.pause();
          releaseWakeLock();
        }
      });

      audio.addEventListener("loadedmetadata", function () {
        seek.max = Math.floor(audio.duration || 0);
        totalTimeEl.textContent = formatTime(audio.duration);
        durationEl.textContent = formatTime(audio.duration);
      });

      audio.addEventListener("timeupdate", function () {
        if (!seek.matches(":active")) {
          seek.value = Math.floor(audio.currentTime || 0);
        }
        currentTimeEl.textContent = formatTime(audio.currentTime);
      });

      audio.addEventListener("play", updatePlayState);
      audio.addEventListener("pause", updatePlayState);
      audio.addEventListener("ended", function () {
        releaseWakeLock();
        updatePlayState();
      });

      seek.addEventListener("input", function () {
        audio.currentTime = Number(seek.value || 0);
      });

      speedButtons.forEach(function (button) {
        button.addEventListener("click", function () {
          var speed = Number(button.getAttribute("data-speed") || "1");
          audio.playbackRate = speed;
          speedButtons.forEach(function (item) {
            item.classList.toggle("active", item === button);
          });
        });
      });

      document.addEventListener("visibilitychange", function () {
        if (document.visibilityState === "visible" && !audio.paused) {
          requestWakeLock();
        }
      });
    })();
  </script>
</body>
</html>
"""


def _audio_directory() -> Path:
    if PRODUCTION_AUDIO_DIR.is_dir():
        return PRODUCTION_AUDIO_DIR
    return LOCAL_AUDIO_DIR


def _is_recent(file_path: Path) -> bool:
    try:
        age_seconds = time.time() - file_path.stat().st_mtime
    except OSError:
        return False
    return age_seconds <= AUDIO_MAX_AGE_SECONDS


def _safe_user_id(user_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", user_id.strip())
    return cleaned or "local"


def _latest_audio_for_user(user_id: str) -> Optional[Path]:
    audio_dir = _audio_directory()
    if not audio_dir.is_dir():
        return None

    pattern = f"briefing_{_safe_user_id(user_id)}_*.mp3"
    files = [path for path in audio_dir.glob(pattern) if path.is_file()]
    if not files:
        return None

    try:
        return max(files, key=lambda path: path.stat().st_mtime)
    except OSError:
        return None


def _delivery_time_for_user(user_id: str) -> str:
    user = get_user(user_id)
    if not user:
        return "your scheduled time"
    return str(user.get("delivery_time") or "your scheduled time")


@app.get("/u/<user_id>")
def user_player(user_id: str):
    now = datetime.now()
    date_text = f"{now.strftime('%A')}, {now.strftime('%B')} {now.day}"
    latest_file = _latest_audio_for_user(user_id)

    audio_url = None
    no_brief_message = None
    if latest_file and _is_recent(latest_file):
        audio_url = url_for("serve_audio", filename=latest_file.name)
    else:
        delivery_time = _delivery_time_for_user(user_id)
        no_brief_message = (
            f"No brief available yet. Your next one arrives at {delivery_time}."
        )

    return render_template_string(
        PLAYER_TEMPLATE,
        date_text=date_text,
        audio_url=audio_url,
        no_brief_message=no_brief_message,
    )


@app.get("/audio/<filename>")
def serve_audio(filename: str):
    if Path(filename).name != filename:
        abort(404)

    audio_dir = _audio_directory()
    file_path = audio_dir / filename

    if not file_path.is_file() or not _is_recent(file_path):
        abort(404)

    return send_from_directory(str(audio_dir), filename, mimetype="audio/mpeg")


@app.get("/health")
def health_check():
    return "OK"


def start_player_server() -> None:
    import subprocess
    import sys
    global _server_started
    with _server_lock:
        if _server_started:
            return
        port = int(os.getenv("PORT", 5000))
        print(f"[player] Launching player subprocess on port {port}", flush=True)
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve())],
            env={**os.environ},
        )
        _server_started = True
        print("[player] Subprocess launched", flush=True)


if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    print(f"[player] Running on port {port}", flush=True)
    app.run(host="0.0.0.0", port=port, use_reloader=False, threaded=True)
