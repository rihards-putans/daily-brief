import os
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import qrcode
from flask import Flask, abort, redirect, render_template_string, request, send_from_directory, url_for

from database import get_user, update_user

try:
    from zoneinfo import ZoneInfo
    _RIGA_TZ = ZoneInfo("Europe/Riga")
except Exception:
    from datetime import timezone
    _RIGA_TZ = timezone(timedelta(hours=2))  # type: ignore[assignment]

PUBLIC_PLAYER_BASE_URL = "https://the-daily-brief-production.up.railway.app"
AUDIO_MAX_AGE_SECONDS = 86400       # 24h — "is this today's brief?"
AUDIO_SERVE_MAX_AGE_SECONDS = 604800  # 7 days — serve history
PRODUCTION_AUDIO_DIR = Path("/data/audio")
LOCAL_AUDIO_DIR = Path("~/ClaudeWorkspace/audio-briefing/output").expanduser()

BOT_URL = "https://t.me/MyBriefingByRPBot"

# QR code — generated once at startup, served as /static/qr.png
_static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')
qr_path = os.path.join(_static_dir, 'qr.png')
try:
    os.makedirs(_static_dir, exist_ok=True)
    qrcode.make(BOT_URL).save(qr_path)
except Exception as _qr_err:
    import logging as _logging
    _logging.warning("QR code generation failed: %s", _qr_err)

app = Flask(__name__, static_folder='static')
_server_started = False
_server_lock = threading.Lock()


# ── Templates ─────────────────────────────────────────────────────────────────

LANDING_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1"/>
  <meta name="theme-color" content="#0b0f14"/>
  <title>The Daily Brief</title>
  <style>
    :root{--bg:#0b0f14;--card:#141b24;--card-edge:rgba(139,157,184,.25);--text:#f4f7ff;--muted:#95a5bd;--accent:#63d0ff;--accent-strong:#34beff;}
    *{box-sizing:border-box;margin:0;}
    html,body{
      background:radial-gradient(circle at top,#1a2635 0%,var(--bg) 56%);
      color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
      min-height:100dvh;display:flex;align-items:center;justify-content:center;padding:32px 20px;
    }
    .wrap{width:min(480px,100%);text-align:center;}
    .eyebrow{font-size:.8rem;letter-spacing:.18em;text-transform:uppercase;color:var(--accent);margin-bottom:24px;font-weight:600;}
    h1{font-size:clamp(2.4rem,9vw,3.8rem);font-weight:800;letter-spacing:-.03em;line-height:1.05;margin-bottom:18px;}
    .sub{font-size:1rem;color:var(--muted);line-height:1.65;margin-bottom:36px;}
    .features{display:flex;flex-direction:column;gap:12px;margin-bottom:36px;text-align:left;}
    .feat{
      background:rgba(255,255,255,.03);border:1px solid rgba(255,255,255,.08);
      border-radius:14px;padding:14px 18px;display:flex;gap:16px;align-items:center;
    }
    .feat-num{
      width:32px;height:32px;flex-shrink:0;border-radius:50%;border:1px solid rgba(99,208,255,.35);
      color:var(--accent);font-size:.8rem;font-weight:700;display:flex;align-items:center;justify-content:center;
    }
    .feat-body strong{display:block;font-size:.95rem;margin-bottom:3px;}
    .feat-body span{font-size:.85rem;color:var(--muted);}
    .cta{
      display:block;width:100%;padding:18px;border-radius:16px;border:0;
      background:linear-gradient(160deg,var(--accent),var(--accent-strong));
      color:#031a24;font-size:1.1rem;font-weight:700;letter-spacing:.01em;text-decoration:none;
    }
    .footer{margin-top:20px;font-size:.8rem;color:var(--muted);opacity:.5;}
  </style>
</head>
<body>
<div class="wrap">
  <p class="eyebrow">The Daily Brief</p>
  <h1>News made<br>for your ears.</h1>
  <p class="sub">A personalised audio news briefing, delivered every morning.<br>Pick your topics. Set your time. Press play.</p>
  <div class="features">
    <div class="feat">
      <div class="feat-num">01</div>
      <div class="feat-body">
        <strong>Your topics, only</strong>
        <span>Bitcoin, AI, geopolitics &mdash; whatever you care about. Nothing else.</span>
      </div>
    </div>
    <div class="feat">
      <div class="feat-num">02</div>
      <div class="feat-body">
        <strong>Spoken, not scrolled</strong>
        <span>A crisp 5&ndash;20 minute audio brief, ready when you wake up.</span>
      </div>
    </div>
    <div class="feat">
      <div class="feat-num">03</div>
      <div class="feat-body">
        <strong>Delivered via Telegram</strong>
        <span>No app to install. Tap the link in your chat and listen.</span>
      </div>
    </div>
  </div>
  <a class="cta" href="https://t.me/MyBriefingByRPBot">Start on Telegram &#8594;</a>
  <p class="footer">Free beta &middot; No credit card required</p>
</div>
</body>
</html>"""


PLAYER_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"/>
  <meta name="theme-color" content="#0b0f14"/>
  <title>The Daily Brief</title>
  <style>
    :root{
      --bg:#0b0f14;--card:#141b24;--card-edge:rgba(139,157,184,.25);
      --text:#f4f7ff;--muted:#95a5bd;--accent:#63d0ff;--accent-strong:#34beff;
      --accent-fade:rgba(99,208,255,.14);--danger:#ff8d8d;
    }
    *{box-sizing:border-box;-webkit-tap-highlight-color:transparent;}
    html,body{margin:0;background:radial-gradient(circle at top,#1a2635 0%,var(--bg) 56%);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;min-height:100%;}
    body{min-height:100dvh;display:flex;align-items:center;justify-content:center;padding:max(16px,env(safe-area-inset-top)) 16px max(16px,env(safe-area-inset-bottom));}
    .card{width:min(640px,100%);border:1px solid var(--card-edge);background:linear-gradient(160deg,rgba(255,255,255,.03),rgba(255,255,255,.01)) var(--card);border-radius:22px;padding:22px 18px;box-shadow:0 22px 65px rgba(0,0,0,.45);}
    /* header */
    .hdr{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;}
    .title{margin:0;font-size:2rem;line-height:1.1;letter-spacing:-.02em;}
    .settings-link{flex-shrink:0;width:36px;height:36px;border-radius:10px;border:1px solid rgba(255,255,255,.12);background:rgba(255,255,255,.04);display:flex;align-items:center;justify-content:center;color:var(--muted);text-decoration:none;font-size:1.1rem;margin-top:4px;}
    .settings-link:hover{border-color:var(--accent);color:var(--accent);}
    .date{margin:6px 0 0;color:var(--muted);font-size:1rem;}
    /* tags */
    .tags{display:flex;flex-wrap:wrap;gap:7px;margin-top:14px;}
    .tag{font-size:.78rem;font-weight:600;padding:4px 11px;border-radius:999px;border:1px solid rgba(99,208,255,.35);color:var(--accent);background:rgba(99,208,255,.08);letter-spacing:.01em;}
    /* countdown */
    .countdown{margin:12px 0 0;font-size:.88rem;color:var(--muted);}
    .countdown strong{color:var(--text);}
    /* status */
    .status{margin:22px 0 0;background:rgba(255,255,255,.03);border:1px solid rgba(255,255,255,.08);border-radius:14px;padding:16px;color:var(--text);font-size:1rem;line-height:1.5;}
    .status.empty{border-color:rgba(255,141,141,.35);color:#ffe5e5;background:rgba(255,141,141,.09);}
    /* player */
    .player{margin-top:22px;display:grid;gap:14px;}
    .play-btn{width:100%;border:0;border-radius:16px;min-height:68px;background:linear-gradient(160deg,var(--accent),var(--accent-strong));color:#031a24;font-size:1.35rem;font-weight:700;letter-spacing:.01em;cursor:pointer;}
    .play-btn:active{transform:translateY(1px) scale(.998);}
    .timeline{display:grid;gap:8px;}
    .range-wrap{background:rgba(255,255,255,.03);border:1px solid rgba(255,255,255,.08);border-radius:999px;padding:5px 10px;}
    input[type="range"]{width:100%;margin:0;accent-color:var(--accent);height:28px;cursor:pointer;}
    .time-row{display:flex;justify-content:space-between;color:var(--muted);font-variant-numeric:tabular-nums;font-size:.96rem;padding:0 2px;}
    .duration{margin:0;color:var(--muted);font-size:.95rem;}
    .speeds{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;}
    .speed-btn{min-height:50px;border-radius:12px;border:1px solid rgba(255,255,255,.14);background:rgba(255,255,255,.04);color:var(--text);font-size:1rem;font-weight:600;cursor:pointer;}
    .speed-btn.active{border-color:var(--accent);background:var(--accent-fade);color:#b8ecff;}
    .hint{margin:4px 2px 0;color:var(--muted);font-size:.84rem;line-height:1.4;}
    /* episodes */
    .episodes{margin-top:28px;}
    .episodes-label{margin:0 0 12px;font-size:.78rem;letter-spacing:.1em;text-transform:uppercase;color:var(--muted);}
    .ep-row{width:100%;display:flex;align-items:center;gap:12px;background:rgba(255,255,255,.02);border:1px solid rgba(255,255,255,.07);border-radius:12px;padding:12px 14px;margin-bottom:8px;color:var(--text);text-align:left;cursor:pointer;font-size:.95rem;font-family:inherit;}
    .ep-row:last-child{margin-bottom:0;}
    .ep-row.ep-active{border-color:rgba(99,208,255,.4);background:rgba(99,208,255,.06);}
    .ep-row:hover:not(.ep-active){border-color:rgba(255,255,255,.15);background:rgba(255,255,255,.04);}
    .ep-dot{width:18px;flex-shrink:0;color:var(--muted);font-size:.75rem;text-align:center;}
    .ep-row.ep-active .ep-dot{color:var(--accent);}
    .ep-label{flex:1;}
    .ep-badge{font-size:.78rem;color:var(--muted);}
    .ep-row.ep-active .ep-badge{color:var(--accent);}
    @media(min-width:700px){.card{padding:26px;}.title{font-size:2.2rem;}}
  </style>
</head>
<body>
<main class="card">
  <div class="hdr">
    <div>
      <h1 class="title">The Daily Brief</h1>
      <p class="date" id="main-date">{{ date_text }}</p>
    </div>
    <a class="settings-link" href="{{ settings_url }}" title="Settings" aria-label="Settings">&#9881;</a>
  </div>

  {% if topics %}
  <div class="tags">{% for t in topics %}<span class="tag">{{ t }}</span>{% endfor %}</div>
  {% endif %}

  {% if next_brief_in %}
  <p class="countdown">Next brief in <strong>{{ next_brief_in }}</strong></p>
  {% endif %}

  {% if audio_url %}
  <audio id="brief-audio" preload="metadata">
    <source src="{{ audio_url }}" type="audio/mpeg"/>
  </audio>
  <section class="player" aria-label="Audio player">
    <button class="play-btn" id="play-toggle" type="button" aria-label="Play or pause">Play</button>
    <div class="timeline">
      <div class="range-wrap">
        <input id="seek" type="range" min="0" max="0" value="0" step="1" aria-label="Seek"/>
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

  {% if episodes|length > 1 %}
  <div class="episodes">
    <p class="episodes-label">Episodes</p>
    {% for ep in episodes %}
    <button class="ep-row{% if ep.is_current %} ep-active{% endif %}"
            type="button"
            data-url="{{ ep.url }}"
            data-label="{{ ep.label }}">
      <span class="ep-dot">{% if ep.is_current %}&#9654;{% else %}&bull;{% endif %}</span>
      <span class="ep-label">{{ ep.label }}</span>
      <span class="ep-badge">{% if ep.is_current %}Now playing{% else %}Play{% endif %}</span>
    </button>
    {% endfor %}
  </div>
  {% endif %}
</main>

<script>
(function(){
  var audio = document.getElementById("brief-audio");
  var mainDate = document.getElementById("main-date");
  var epRows = document.querySelectorAll(".ep-row");
  var wakeLock = null;

  function requestWakeLock(){
    if(!("wakeLock"in navigator))return;
    navigator.wakeLock.request("screen").then(function(wl){wakeLock=wl;}).catch(function(){});
  }
  function releaseWakeLock(){
    if(!wakeLock)return;
    wakeLock.release().catch(function(){});
    wakeLock=null;
  }
  function updatePlayState(){
    var btn=document.getElementById("play-toggle");
    if(btn&&audio)btn.textContent=audio.paused?"Play":"Pause";
  }

  epRows.forEach(function(btn){
    btn.addEventListener("click",function(){
      if(!audio)return;
      var url=btn.getAttribute("data-url");
      var label=btn.getAttribute("data-label");
      audio.pause();
      audio.src=url;
      audio.load();
      if(mainDate)mainDate.textContent=label;
      epRows.forEach(function(b){
        b.classList.remove("ep-active");
        b.querySelector(".ep-dot").innerHTML="&bull;";
        b.querySelector(".ep-badge").textContent="Play";
      });
      btn.classList.add("ep-active");
      btn.querySelector(".ep-dot").innerHTML="&#9654;";
      btn.querySelector(".ep-badge").textContent="Now playing";
      audio.play().then(function(){requestWakeLock();updatePlayState();}).catch(function(){updatePlayState();});
    });
  });

  if(!audio)return;

  var playToggle=document.getElementById("play-toggle");
  var seek=document.getElementById("seek");
  var currentTimeEl=document.getElementById("current-time");
  var totalTimeEl=document.getElementById("total-time");
  var durationEl=document.getElementById("duration-display");
  var speedButtons=document.querySelectorAll(".speed-btn");

  function formatTime(s){
    if(!Number.isFinite(s)||s<0)return"00:00";
    var t=Math.floor(s),m=Math.floor(t/60),sec=t%60;
    return String(m).padStart(2,"0")+":"+String(sec).padStart(2,"0");
  }

  if(playToggle){
    playToggle.addEventListener("click",function(){
      if(audio.paused){audio.play();requestWakeLock();}
      else{audio.pause();releaseWakeLock();}
    });
  }

  audio.addEventListener("loadedmetadata",function(){
    seek.max=Math.floor(audio.duration||0);
    totalTimeEl.textContent=formatTime(audio.duration);
    durationEl.textContent=formatTime(audio.duration);
  });
  audio.addEventListener("timeupdate",function(){
    if(!seek.matches(":active"))seek.value=Math.floor(audio.currentTime||0);
    currentTimeEl.textContent=formatTime(audio.currentTime);
  });
  audio.addEventListener("play",updatePlayState);
  audio.addEventListener("pause",updatePlayState);
  audio.addEventListener("ended",function(){releaseWakeLock();updatePlayState();});
  seek.addEventListener("input",function(){audio.currentTime=Number(seek.value||0);});
  speedButtons.forEach(function(btn){
    btn.addEventListener("click",function(){
      audio.playbackRate=Number(btn.getAttribute("data-speed")||"1");
      speedButtons.forEach(function(b){b.classList.toggle("active",b===btn);});
    });
  });
  document.addEventListener("visibilitychange",function(){
    if(document.visibilityState==="visible"&&!audio.paused)requestWakeLock();
  });
})();
</script>
</body>
</html>"""


SETTINGS_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"/>
  <meta name="theme-color" content="#0b0f14"/>
  <title>Settings &mdash; The Daily Brief</title>
  <style>
    :root{--bg:#0b0f14;--card:#141b24;--card-edge:rgba(139,157,184,.25);--text:#f4f7ff;--muted:#95a5bd;--accent:#63d0ff;--accent-strong:#34beff;--accent-fade:rgba(99,208,255,.14);}
    *{box-sizing:border-box;-webkit-tap-highlight-color:transparent;}
    html,body{margin:0;background:radial-gradient(circle at top,#1a2635 0%,var(--bg) 56%);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;min-height:100%;}
    body{min-height:100dvh;display:flex;align-items:flex-start;justify-content:center;padding:max(20px,env(safe-area-inset-top)) 16px max(20px,env(safe-area-inset-bottom));}
    .card{width:min(600px,100%);border:1px solid var(--card-edge);background:linear-gradient(160deg,rgba(255,255,255,.03),rgba(255,255,255,.01)) var(--card);border-radius:22px;padding:22px 18px;box-shadow:0 22px 65px rgba(0,0,0,.45);}
    .back{display:inline-flex;align-items:center;gap:6px;font-size:.85rem;color:var(--muted);text-decoration:none;margin-bottom:20px;}
    .back:hover{color:var(--text);}
    h1{margin:0 0 6px;font-size:1.6rem;letter-spacing:-.02em;}
    .sub{margin:0 0 24px;color:var(--muted);font-size:.92rem;}
    .banner{margin-bottom:20px;padding:12px 16px;border-radius:12px;background:rgba(99,208,255,.1);border:1px solid rgba(99,208,255,.35);color:#b8ecff;font-size:.92rem;}
    .field{margin-bottom:20px;}
    label{display:block;font-size:.85rem;color:var(--muted);margin-bottom:7px;letter-spacing:.02em;}
    input[type="text"],select{
      width:100%;background-color:rgba(255,255,255,.04);
      border:1px solid rgba(255,255,255,.12);border-radius:12px;
      color:var(--text);font-size:1rem;padding:12px 14px;
      outline:none;-webkit-appearance:none;appearance:none;font-family:inherit;
    }
    input[type="text"]:focus,select:focus{border-color:var(--accent);}
    select{
      background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='8' viewBox='0 0 12 8'%3E%3Cpath d='M1 1l5 5 5-5' stroke='%2395a5bd' stroke-width='1.5' fill='none' stroke-linecap='round'/%3E%3C/svg%3E");
      background-repeat:no-repeat;background-position:right 14px center;padding-right:36px;
    }
    select option{background:#141b24;color:var(--text);}
    .field-hint{margin:6px 0 0;font-size:.8rem;color:var(--muted);}
    .save-btn{width:100%;border:0;border-radius:14px;min-height:56px;background:linear-gradient(160deg,var(--accent),var(--accent-strong));color:#031a24;font-size:1.05rem;font-weight:700;cursor:pointer;margin-top:8px;font-family:inherit;}
    .save-btn:active{transform:translateY(1px);}
    @media(min-width:700px){.card{padding:26px;}}
  </style>
</head>
<body>
<div class="card">
  <a class="back" href="{{ player_url }}">&#8592; Back to player</a>
  <h1>Settings</h1>
  <p class="sub">Changes take effect from your next brief.</p>

  {% if saved %}
  <div class="banner">Settings saved successfully.</div>
  {% endif %}

  <form method="POST" action="{{ settings_url }}">
    <div class="field">
      <label for="topics">Topics</label>
      <input type="text" id="topics" name="topics" value="{{ user.topics or '' }}" placeholder="e.g. Bitcoin, AI, Geopolitics"/>
      <p class="field-hint">Comma-separated. Each topic becomes a separate segment in your brief.</p>
    </div>

    <div class="field">
      <label for="duration">Duration</label>
      <select id="duration" name="duration_minutes">
        {% for d in [5, 10, 15, 20] %}
        <option value="{{ d }}"{% if user.duration_minutes == d %} selected{% endif %}>{{ d }} minutes</option>
        {% endfor %}
      </select>
    </div>

    <div class="field">
      <label for="delivery_time">Delivery time</label>
      <input type="text" id="delivery_time" name="delivery_time" value="{{ user.delivery_time or '' }}" placeholder="07:00"/>
      <p class="field-hint">24-hour format. Riga timezone (EET/EEST).</p>
    </div>

    <div class="field">
      <label for="voice">Voice</label>
      <select id="voice" name="voice_name">
        {% for v in ['Bella', 'Onyx', 'Emma', 'George'] %}
        <option value="{{ v }}"{% if user.voice_name == v %} selected{% endif %}>{{ v }}</option>
        {% endfor %}
      </select>
    </div>

    <div class="field">
      <label for="recency">News freshness</label>
      <select id="recency" name="recency_hours">
        {% for val, lbl in [(1, 'Last 1 hour'), (6, 'Last 6 hours'), (12, 'Last 12 hours'), (24, 'Last 24 hours')] %}
        <option value="{{ val }}"{% if user.recency_hours == val %} selected{% endif %}>{{ lbl }}</option>
        {% endfor %}
      </select>
    </div>

    <button class="save-btn" type="submit">Save settings</button>
  </form>
</div>
</body>
</html>"""


# ── Helpers ───────────────────────────────────────────────────────────────────

def _audio_directory() -> Path:
    if PRODUCTION_AUDIO_DIR.is_dir():
        return PRODUCTION_AUDIO_DIR
    return LOCAL_AUDIO_DIR


def _is_recent(file_path: Path) -> bool:
    try:
        return (time.time() - file_path.stat().st_mtime) <= AUDIO_MAX_AGE_SECONDS
    except OSError:
        return False


def _can_serve(file_path: Path) -> bool:
    try:
        return (time.time() - file_path.stat().st_mtime) <= AUDIO_SERVE_MAX_AGE_SECONDS
    except OSError:
        return False


def _safe_user_id(user_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", user_id.strip())
    return cleaned or "local"


def _latest_audio_for_user(user_id: str) -> Optional[Path]:
    audio_dir = _audio_directory()
    if not audio_dir.is_dir():
        return None
    pattern = f"briefing_{_safe_user_id(user_id)}_*.mp3"
    files = [p for p in audio_dir.glob(pattern) if p.is_file() and "_clip_" not in p.name]
    if not files:
        return None
    try:
        return max(files, key=lambda p: p.stat().st_mtime)
    except OSError:
        return None


def _all_audio_for_user(user_id: str) -> list:
    """Return paths for last 7 days, sorted newest first."""
    audio_dir = _audio_directory()
    if not audio_dir.is_dir():
        return []
    pattern = f"briefing_{_safe_user_id(user_id)}_*.mp3"
    now = time.time()
    files = []
    for p in audio_dir.glob(pattern):
        if not p.is_file() or "_clip_" in p.name:
            continue
        try:
            if (now - p.stat().st_mtime) <= AUDIO_SERVE_MAX_AGE_SECONDS:
                files.append(p)
        except OSError:
            continue
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files


def _parse_episode_label(path: Path) -> str:
    """Parse briefing_{uid}_{YYYYMMDD_HHMMSS}.mp3 into a human date label."""
    parts = path.stem.split("_")
    # Last two parts are YYYYMMDD and HHMMSS
    try:
        date_str = parts[-2]
        dt = datetime.strptime(date_str, "%Y%m%d")
        return dt.strftime("%A, %-d %B")
    except (ValueError, IndexError):
        pass
    try:
        mtime = path.stat().st_mtime
        dt = datetime.fromtimestamp(mtime)
        return dt.strftime("%A, %-d %B")
    except OSError:
        return path.stem


def _next_brief_in(delivery_time: Optional[str]) -> Optional[str]:
    """Return time until next brief, e.g. '3h 45m'. None if delivery_time unknown."""
    if not delivery_time or ":" not in str(delivery_time):
        return None
    try:
        now = datetime.now(_RIGA_TZ)
        h, m = map(int, str(delivery_time).split(":"))
        target = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        diff_min = int((target - now).total_seconds() / 60)
        hours, mins = divmod(diff_min, 60)
        if hours == 0:
            return f"{mins}m"
        if mins == 0:
            return f"{hours}h"
        return f"{hours}h {mins}m"
    except Exception:
        return None


# ── Routes ────────────────────────────────────────────────────────────────────

@app.get("/")
def landing():
    qr_img = '<img src="/static/qr.png" alt="Scan to open in Telegram" style="width:140px;display:block;margin:24px auto 0;">' if os.path.exists(qr_path) else ''
    # Use string replacement — LANDING_TEMPLATE contains CSS braces which break render_template_string
    html = LANDING_TEMPLATE.replace('https://t.me/MyBriefingByRPBot', BOT_URL).replace('</body>', f'{qr_img}</body>')
    return html


@app.get("/u/<user_id>")
def user_player(user_id: str):
    all_files = _all_audio_for_user(user_id)
    hero_file = all_files[0] if all_files else None

    audio_url = None
    no_brief_message = None
    current_url = None

    if hero_file:
        audio_url = url_for("serve_audio", filename=hero_file.name)
        current_url = audio_url
        date_text = _parse_episode_label(hero_file)
    else:
        now = datetime.now()
        date_text = f"{now.strftime('%A')}, {now.day} {now.strftime('%B')}"
        user = get_user(user_id)
        delivery_time = str(user.get("delivery_time") or "your scheduled time") if user else "your scheduled time"
        no_brief_message = f"No brief available yet. Your next one arrives at {delivery_time}."

    user = get_user(user_id)
    topics = []
    next_brief_in_str = None
    if user:
        raw = user.get("topics") or ""
        topics = [t.strip() for t in raw.split(",") if t.strip()]
        # Show countdown only when there's no brief from today
        if not (hero_file and _is_recent(hero_file)):
            next_brief_in_str = _next_brief_in(user.get("delivery_time"))

    episodes = [
        {
            "url": url_for("serve_audio", filename=f.name),
            "label": _parse_episode_label(f),
            "is_current": (url_for("serve_audio", filename=f.name) == current_url),
        }
        for f in all_files
    ]

    return render_template_string(
        PLAYER_TEMPLATE,
        date_text=date_text,
        audio_url=audio_url,
        no_brief_message=no_brief_message,
        topics=topics,
        next_brief_in=next_brief_in_str,
        settings_url=url_for("user_settings", user_id=user_id),
        episodes=episodes,
    )


@app.get("/u/<user_id>/settings")
def user_settings(user_id: str):
    user = get_user(user_id)
    if not user:
        abort(404)
    return render_template_string(
        SETTINGS_TEMPLATE,
        user=user,
        saved=False,
        player_url=url_for("user_player", user_id=user_id),
        settings_url=url_for("user_settings", user_id=user_id),
    )


@app.post("/u/<user_id>/settings")
def user_settings_save(user_id: str):
    user = get_user(user_id)
    if not user:
        abort(404)

    topics = request.form.get("topics", "").strip()
    voice_name = request.form.get("voice_name", "Onyx")
    delivery_time = request.form.get("delivery_time", "").strip()

    try:
        duration_minutes = int(request.form.get("duration_minutes", "10"))
        if duration_minutes not in (5, 10, 15, 20):
            duration_minutes = 10
    except ValueError:
        duration_minutes = 10

    try:
        recency_hours = int(request.form.get("recency_hours", "24"))
        if recency_hours not in (1, 6, 12, 24):
            recency_hours = 24
    except ValueError:
        recency_hours = 24

    if voice_name not in ("Bella", "Onyx", "Emma", "George"):
        voice_name = "Onyx"

    if delivery_time and ":" in delivery_time:
        try:
            h, m = map(int, delivery_time.split(":"))
            if not (0 <= h <= 23 and 0 <= m <= 59):
                delivery_time = user.get("delivery_time") or ""
        except ValueError:
            delivery_time = user.get("delivery_time") or ""

    update_user(
        user_id,
        topics=topics,
        duration_minutes=duration_minutes,
        delivery_time=delivery_time or None,
        voice_name=voice_name,
        recency_hours=recency_hours,
    )

    updated_user = get_user(user_id)
    return render_template_string(
        SETTINGS_TEMPLATE,
        user=updated_user,
        saved=True,
        player_url=url_for("user_player", user_id=user_id),
        settings_url=url_for("user_settings", user_id=user_id),
    )


@app.get("/audio/<filename>")
def serve_audio(filename: str):
    if Path(filename).name != filename:
        abort(404)
    audio_dir = _audio_directory()
    file_path = audio_dir / filename
    if not file_path.is_file() or not _can_serve(file_path):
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
