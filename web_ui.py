#!/usr/bin/env python3
"""
Interface graphique web locale pour unchk-offline (100 % stdlib Python, 0 dépendance).
Assistant pas-à-pas exclusivement sur 127.0.0.1 avec jeton anti-CSRF généré à chaque lancement.
"""
import concurrent.futures
import html as html_lib
import json
import os
import secrets
import socket
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import avatar_art
import unchk_offline as core


MAX_BODY_BYTES = 65536  # 64 Ko max par requête JSON locale
RATE_LIMIT_MAX = 10     # Max 10 tentatives de connexion par fenêtre
RATE_LIMIT_WINDOW = 60  # Fenêtre de 60 secondes


def _format_rec_queue_label(rec: dict) -> str:
    """Formate un libellé concis pour la file d'attente vidéo (date, titre, groupe)."""
    date_s = str(rec.get("date_iso") or "").strip()
    title_s = str(rec.get("title") or rec.get("name") or "Séance").strip()
    grp_s = str(rec.get("group") or "").strip()
    base = f"{date_s} - {title_s}" if date_s else title_s
    return f"{base} [{grp_s}]" if grp_s else base


def _build_download_queue(chosen: list, allowed_sections: set = None) -> tuple:
    """Retourne (unit_label, total_items, queue_items) pour un téléchargement de cours ou chapitres."""
    if allowed_sections and len(chosen) == 1:
        sorted_secs = sorted(allowed_sections)
        q_items = [
            {"key": f"sec:{n}", "label": f"Chapitre {n}" if n > 0 else "Général", "status": "pending"}
            for n in sorted_secs
        ]
        return ("chapitres", len(sorted_secs), q_items)
    q_items = []
    for c in chosen:
        cname_raw = html_lib.unescape(c.get("fullname") or f"Cours_{c['id']}")
        q_items.append({"key": core.sanitize_name(cname_raw, max_len=60), "label": cname_raw, "status": "pending"})
    return ("cours", len(chosen), q_items)


class AppState:
    def __init__(self, default_output: str):
        self.lock = threading.Lock()
        self.token = secrets.token_hex(24)
        self.connect_timestamps = []
        self.client = None
        self.courses = []
        self.scanned_recordings = {}
        self.default_output = str(core.validate_output_dir(default_output))
        self.running = False
        self.done = False
        self.cancelled = False
        self.total_courses = 0
        self.completed_courses = 0
        self.unit_label = "cours"
        self.total_items = 0
        self.completed_items = 0
        self.queue_items = []
        self.downloaded = 0
        self.videos_downloaded = 0
        self.skipped = 0
        self.bytes_total = 0
        self.active_courses = []
        self.active_video = None
        self.active_videos = {}
        self.finished_courses = []
        self.errors = []
        self.output_dir = self.default_output
        self.started_at = 0.0
        self.elapsed = 0.0
        self.last_percent = 0.0
        self.current_job_meta = None
        self.cancel_event = threading.Event()
        self.update_checked = False
        self.update_info = {"current_version": core.__version__, "update": None, "announcement": None}

        # État du mode veille (surveillance automatique des nouvelles vidéos BigBlueButton)
        self.watch_active = False
        self.watch_scanning = False
        self.watch_expired = False
        self.watch_interval_min = core.WATCH_DEFAULT_MINUTES
        self.watch_course_count = 0
        self.watch_cycle = 0
        self.watch_videos_total = 0
        self.watch_last_check = ""
        self.watch_next_check_ts = 0.0
        self.watch_output_dir = self.default_output
        self.watch_active_video = None
        self.watch_logs = []
        self.watch_stop_event = threading.Event()
        self.watch_wake_event = threading.Event()

    def add_watch_log(self, msg: str, kind: str = "info"):
        stamp = time.strftime("%H:%M:%S")
        with self.lock:
            self.watch_logs.insert(0, {"time": stamp, "text": msg, "kind": kind})
            if len(self.watch_logs) > 40:
                self.watch_logs = self.watch_logs[:40]

    def allow_connect_attempt(self) -> bool:
        now = time.monotonic()
        with self.lock:
            self.connect_timestamps = [t for t in self.connect_timestamps if now - t < RATE_LIMIT_WINDOW]
            if len(self.connect_timestamps) >= RATE_LIMIT_MAX:
                return False
            self.connect_timestamps.append(now)
            return True

    def reset_job(
        self,
        total: int,
        output_dir: str,
        unit_label: str = "cours",
        total_items: int = None,
        queue_items: list = None,
    ):
        with self.lock:
            self.cancel_event = threading.Event()
            self.running = True
            self.done = False
            self.cancelled = False
            self.total_courses = max(1, total)
            self.completed_courses = 0
            self.unit_label = unit_label
            self.total_items = max(1, total_items if total_items is not None else total)
            self.completed_items = 0
            self.queue_items = [dict(q) for q in (queue_items or [])]
            self.downloaded = 0
            self.videos_downloaded = 0
            self.skipped = 0
            self.bytes_total = 0
            self.active_courses = []
            self.active_video = None
            self.active_videos = {}
            self.finished_courses = []
            self.errors = []
            self.output_dir = output_dir
            self.started_at = time.time()
            self.elapsed = 0.0
            self.last_percent = 0.0

    def set_queue_status(self, key: str, status: str, label: str = None):
        if not key:
            return
        with self.lock:
            for q in self.queue_items:
                if q.get("key") == key:
                    q["status"] = status
                    if label:
                        q["label"] = label
                    break

    def mark_item_done(self, key: str = "", status: str = "done", remove_video_key: str = ""):
        with self.lock:
            if remove_video_key:
                self.active_videos.pop(remove_video_key, None)
            if key:
                for q in self.queue_items:
                    if q.get("key") == key:
                        q["status"] = status
                        break
            if status in ("done", "skipped"):
                self.completed_items = min(self.total_items, self.completed_items + 1)
            self._compute_percent_unlocked()

    def _compute_percent_unlocked(self) -> float:
        is_failed = self.done and (not self.cancelled) and len(self.errors) > 0 and self.downloaded == 0 and self.skipped == 0
        if self.done and not self.cancelled and not is_failed:
            self.last_percent = 100.0
            return 100.0
        if self.cancelled or is_failed:
            return round(self.last_percent, 1)
        if not self.total_courses:
            return 0.0
        if self.unit_label == "vidéos":
            denom = max(1, self.total_items)
            partial = 0.0
            for v in self.active_videos.values():
                if v["total_bytes"] > 0:
                    frac = min(0.99, max(0.01, v["done_bytes"] / v["total_bytes"]))
                else:
                    frac = 0.25
                partial += frac
            pct = ((self.completed_items + partial) / denom) * 100.0
        elif self.unit_label == "chapitres":
            denom = max(1, self.total_items)
            active_n = sum(1 for q in self.queue_items if q.get("status") == "active")
            partial = active_n * 0.25 if active_n else (0.1 if self.active_courses else 0.0)
            pct = ((self.completed_items + partial) / denom) * 100.0
        else:
            partial = 0.0
            counted = set()
            for v in self.active_videos.values():
                c = v["course"]
                if v["total_bytes"] > 0:
                    frac = min(0.99, max(0.01, v["done_bytes"] / v["total_bytes"]))
                else:
                    frac = 0.25
                if c not in counted:
                    partial += frac
                    counted.add(c)
            rem_active = max(0, len(self.active_courses) - len(counted))
            partial += rem_active * 0.15
            pct = ((self.completed_courses + partial) / self.total_courses) * 100.0
        pct = round(max(0.0, min(99.5 if self.running else 100.0, pct)), 1)
        if self.completed_items > 0 or self.completed_courses > 0:
            pct = max(self.last_percent, pct)
        if self.active_videos or self.completed_items > 0 or self.completed_courses > 0 or pct > self.last_percent:
            self.last_percent = pct
        return round(self.last_percent, 1)

    def snapshot(self) -> dict:
        with self.lock:
            elapsed = (time.time() - self.started_at) if self.running else self.elapsed
            pct = self._compute_percent_unlocked()
            is_failed = self.done and (not self.cancelled) and len(self.errors) > 0 and self.downloaded == 0 and self.skipped == 0
            minimal_finished = [
                {
                    "course": f["course"],
                    "downloaded": f["downloaded"],
                    "videos_downloaded": f.get("videos_downloaded", 0),
                    "skipped": f["skipped"],
                    "bytes": f["bytes"],
                    "error_count": len(f.get("errors", [])),
                    "cancelled": bool(f.get("cancelled")),
                }
                for f in self.finished_courses
            ]
            active_vids = [
                {
                    "course": v["course"],
                    "filename": v["filename"],
                    "done_mb": v["done_mb"],
                    "total_mb": v["total_mb"],
                    "speed_mbs": v["speed_mbs"],
                    "speed_text": v.get("speed_text", ""),
                    "percent": v["percent"],
                }
                for v in self.active_videos.values()
            ]
            queue_view = [{"label": q["label"], "status": q["status"]} for q in self.queue_items]
            friendly_errors = [core.format_user_error(e) for e in self.errors[:15]]
            return {
                "running": self.running,
                "done": self.done,
                "cancelled": self.cancelled,
                "failed": is_failed,
                "percent": pct,
                "unit_label": self.unit_label,
                "total_items": self.total_items,
                "completed_items": self.completed_items,
                "queue": queue_view,
                "total_courses": self.total_courses,
                "completed_courses": self.completed_courses,
                "downloaded": self.downloaded,
                "videos_downloaded": self.videos_downloaded,
                "skipped": self.skipped,
                "mb": round(self.bytes_total / (1024 * 1024), 2),
                "active": list(self.active_courses),
                "active_video": dict(self.active_video) if self.active_video else None,
                "active_videos": active_vids,
                "finished": minimal_finished,
                "error_count": len(self.errors),
                "errors": list(self.errors[:15]),
                "friendly_errors": friendly_errors,
                "output_dir": self.output_dir,
                "elapsed": round(elapsed, 1),
            }

    def watch_snapshot(self) -> dict:
        with self.lock:
            now = time.time()
            rem = (
                max(0, int(self.watch_next_check_ts - now))
                if (self.watch_active and not self.watch_scanning and self.watch_next_check_ts > 0)
                else 0
            )
            return {
                "active": self.watch_active,
                "scanning": self.watch_scanning,
                "expired": self.watch_expired,
                "interval_min": self.watch_interval_min,
                "course_count": self.watch_course_count,
                "cycle": self.watch_cycle,
                "videos_total": self.watch_videos_total,
                "last_check": self.watch_last_check,
                "seconds_until_next": rem,
                "output_dir": self.watch_output_dir,
                "active_video": dict(self.watch_active_video) if self.watch_active_video else None,
                "logs": list(self.watch_logs),
            }


def open_folder_in_os(path_str: str):
    p = core.validate_output_dir(path_str)
    core.open_folder_in_os(p)


def pick_folder_in_os(initial_dir: str = "") -> str:
    """Délègue au sélecteur natif partagé de unchk_offline."""
    return core.pick_folder_in_os(initial_dir)


def find_free_port(start_port: int = 8765) -> int:
    for port in range(start_port, start_port + 50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    return 0


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<meta name="description" content="Interface locale sécurisée pour sauvegarder et classer hors-ligne tes cours Moodle UN-CHK." />
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Cdefs%3E%3ClinearGradient id='g' x1='0' y1='0' x2='1' y2='1'%3E%3Cstop offset='0' stop-color='%230072bc'/%3E%3Cstop offset='0.5' stop-color='%2300a651'/%3E%3Cstop offset='1' stop-color='%23f7941d'/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='64' height='64' rx='14' fill='url(%23g)'/%3E%3Ctext x='32' y='41' text-anchor='middle' fill='white' font-family='sans-serif' font-weight='800' font-size='26'%3EUN%3C/text%3E%3C/svg%3E" />
<title>unchk-offline : Sauvegarde hors-ligne Moodle UN-CHK</title>
<style>
  :root {
    --bg: #070d19;
    --surface: rgba(15, 23, 42, 0.78);
    --surface-soft: rgba(15, 23, 42, 0.52);
    --surface-inset: rgba(2, 6, 23, 0.62);
    --border: rgba(148, 163, 184, 0.16);
    --border-strong: rgba(56, 189, 248, 0.4);
    --text: #f1f5f9;
    --muted: #94a3b8;
    --unchk-blue: #0072bc;
    --unchk-sky: #38bdf8;
    --unchk-green: #00a651;
    --unchk-orange: #f7941d;
    --danger: #ef4444;
    --radius: 16px;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: "IBM Plex Sans", "Segoe UI", system-ui, -apple-system, sans-serif;
    background: var(--bg);
    color: var(--text);
    min-height: 100vh;
    overflow-x: hidden;
    line-height: 1.55;
  }
  #bg-canvas {
    position: fixed;
    inset: 0;
    z-index: 0;
    pointer-events: none;
  }
  .container {
    position: relative;
    z-index: 1;
    max-width: 1020px;
    margin: 0 auto;
    padding: 1.6rem 1.15rem 3.5rem;
  }

  /* En-tête minimaliste */
  header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 1rem;
    flex-wrap: wrap;
    margin-bottom: 1.4rem;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 0.85rem;
  }
  .logo-badge {
    width: 44px;
    height: 44px;
    border-radius: 12px;
    background: linear-gradient(135deg, var(--unchk-blue), var(--unchk-green) 54%, var(--unchk-orange));
    display: grid;
    place-items: center;
    font-weight: 800;
    font-size: 0.98rem;
    letter-spacing: -0.4px;
    color: #fff;
    box-shadow: 0 8px 22px rgba(0, 114, 188, 0.28);
    flex-shrink: 0;
  }
  h1 {
    font-size: 1.38rem;
    font-weight: 800;
    letter-spacing: -0.02em;
    color: #f8fafc;
  }
  .subtitle { color: var(--muted); font-size: 0.83rem; }
  .header-right {
    display: flex;
    align-items: center;
    gap: 0.65rem;
    flex-wrap: wrap;
  }
  .pill {
    display: inline-flex;
    align-items: center;
    gap: 0.42rem;
    padding: 0.3rem 0.72rem;
    border-radius: 999px;
    font-size: 0.76rem;
    font-weight: 600;
    background: rgba(0, 166, 81, 0.13);
    border: 1px solid rgba(0, 166, 81, 0.32);
    color: #4ade80;
  }
  .pill-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: #4ade80;
  }

  /* Barre d'étapes du parcours */
  .stepper {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 0.5rem;
    margin-bottom: 1.35rem;
  }
  @media (max-width: 560px) {
    .stepper { grid-template-columns: repeat(2, 1fr); }
  }
  .step-pill {
    display: flex;
    align-items: center;
    gap: 0.55rem;
    padding: 0.55rem 0.8rem;
    border-radius: 12px;
    border: 1px solid var(--border);
    background: var(--surface-soft);
    color: var(--muted);
    font-size: 0.82rem;
    font-weight: 600;
    transition: border-color 0.2s, background 0.2s, color 0.2s;
  }
  .step-pill.clickable { cursor: pointer; }
  .step-pill.clickable:hover { border-color: rgba(148, 163, 184, 0.36); color: #e2e8f0; }
  .step-pill.active {
    background: rgba(0, 114, 188, 0.18);
    border-color: rgba(56, 189, 248, 0.55);
    color: #f0f9ff;
  }
  .step-pill.done {
    background: rgba(0, 166, 81, 0.12);
    border-color: rgba(0, 166, 81, 0.35);
    color: #86efac;
  }
  .step-idx {
    width: 22px;
    height: 22px;
    border-radius: 7px;
    display: grid;
    place-items: center;
    font-size: 0.75rem;
    font-weight: 800;
    background: rgba(148, 163, 184, 0.16);
    color: inherit;
    flex-shrink: 0;
  }
  .step-pill.active .step-idx { background: var(--unchk-blue); color: #fff; }
  .step-pill.done .step-idx { background: var(--unchk-green); color: #fff; }

  /* Cartes wizard : 1 seule visible à la fois */
  .wizard-step {
    display: none;
    animation: stepFade 0.22s ease;
  }
  .wizard-step.is-active { display: block; }
  @keyframes stepFade {
    from { opacity: 0; transform: translateY(6px); }
    to { opacity: 1; transform: translateY(0); }
  }
  .card {
    background: var(--surface);
    backdrop-filter: blur(18px);
    -webkit-backdrop-filter: blur(18px);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 1.6rem;
    box-shadow: 0 20px 50px rgba(0, 0, 0, 0.38);
  }
  .card-narrow {
    max-width: 640px;
    margin: 0 auto;
  }
  .card-top-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
    flex-wrap: wrap;
    margin-bottom: 1.15rem;
  }
  .card-heading {
    font-size: 1.2rem;
    font-weight: 800;
    letter-spacing: -0.015em;
    color: #f8fafc;
    margin-bottom: 0.25rem;
  }
  .card-sub {
    font-size: 0.86rem;
    color: var(--muted);
    margin-bottom: 1.2rem;
  }
  .session-chip {
    display: inline-flex;
    align-items: center;
    gap: 0.45rem;
    font-size: 0.79rem;
    color: #bae6fd;
    background: rgba(0, 114, 188, 0.14);
    border: 1px solid rgba(56, 189, 248, 0.28);
    padding: 0.28rem 0.7rem;
    border-radius: 999px;
  }

  /* Formulaires */
  .grid-2 {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 0.9rem;
  }
  @media (max-width: 620px) { .grid-2 { grid-template-columns: 1fr; } }
  .field { margin-bottom: 0.95rem; }
  label.field-label {
    display: block;
    font-size: 0.82rem;
    font-weight: 600;
    color: #cbd5e1;
    margin-bottom: 0.38rem;
  }
  input[type="text"], input[type="password"], select.select-input {
    width: 100%;
    padding: 0.72rem 0.9rem;
    border-radius: 10px;
    border: 1px solid var(--border);
    background: var(--surface-inset);
    color: var(--text);
    font-size: 0.91rem;
    font-family: inherit;
    outline: none;
    transition: border-color 0.2s, box-shadow 0.2s;
  }
  input[type="text"]:focus, input[type="password"]:focus, select.select-input:focus {
    border-color: var(--unchk-sky);
    box-shadow: 0 0 0 3px rgba(56, 189, 248, 0.14);
  }
  .input-row {
    display: flex;
    gap: 0.5rem;
    align-items: stretch;
  }
  .input-row input { flex: 1; min-width: 0; }
  .hint { font-size: 0.78rem; color: var(--muted); margin-top: 0.35rem; }

  /* Boutons */
  .btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 0.45rem;
    padding: 0.68rem 1.2rem;
    border-radius: 10px;
    border: 1px solid transparent;
    font-weight: 700;
    font-size: 0.88rem;
    font-family: inherit;
    cursor: pointer;
    transition: opacity 0.16s, background 0.16s, border-color 0.16s, transform 0.12s;
  }
  .btn:active { transform: translateY(1px); }
  .btn:disabled { opacity: 0.45; cursor: not-allowed; transform: none; }
  .btn-primary {
    background: linear-gradient(135deg, var(--unchk-blue), #0284c7);
    color: #fff;
    box-shadow: 0 8px 20px rgba(0, 114, 188, 0.28);
  }
  .btn-primary:hover:not(:disabled) { opacity: 0.94; }
  .btn-success {
    background: linear-gradient(135deg, var(--unchk-green), #16a34a);
    color: #fff;
    box-shadow: 0 8px 20px rgba(0, 166, 81, 0.25);
  }
  .btn-ghost {
    background: rgba(148, 163, 184, 0.1);
    color: var(--text);
    border-color: var(--border);
  }
  .btn-ghost:hover:not(:disabled) { background: rgba(148, 163, 184, 0.18); }
  .btn-danger {
    background: rgba(239, 68, 68, 0.13);
    color: #fca5a5;
    border-color: rgba(239, 68, 68, 0.35);
  }
  .btn-danger:hover:not(:disabled) { background: rgba(239, 68, 68, 0.22); }
  .btn-sm { padding: 0.42rem 0.78rem; font-size: 0.8rem; border-radius: 8px; }
  .btn-full { width: 100%; }
  .link-btn {
    background: none;
    border: none;
    color: #7dd3fc;
    font-size: 0.8rem;
    font-weight: 600;
    cursor: pointer;
    text-decoration: underline;
    padding: 0.15rem 0.25rem;
    font-family: inherit;
  }

  /* Bannières info / erreur / plateforme */
  .platform-banner {
    margin-bottom: 1rem;
    padding: 0.65rem 0.9rem;
    border-radius: 10px;
    font-size: 0.83rem;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.65rem;
    flex-wrap: wrap;
    background: rgba(0, 166, 81, 0.1);
    border: 1px solid rgba(0, 166, 81, 0.3);
    color: #86efac;
  }
  .platform-banner.unknown {
    background: rgba(247, 148, 29, 0.1);
    border-color: rgba(247, 148, 29, 0.35);
    color: #fdba74;
  }
  .info-strip {
    margin-bottom: 1rem;
    padding: 0.65rem 0.9rem;
    border-radius: 10px;
    font-size: 0.82rem;
    background: rgba(0, 114, 188, 0.1);
    border: 1px solid rgba(56, 189, 248, 0.25);
    color: #bae6fd;
  }
  .status-box {
    margin-top: 0.85rem;
    padding: 0.72rem 0.95rem;
    border-radius: 10px;
    font-size: 0.85rem;
    display: none;
  }
  .status-box.show { display: block; }
  .status-box.err {
    background: rgba(239, 68, 68, 0.12);
    border: 1px solid rgba(239, 68, 68, 0.35);
    color: #fca5a5;
  }
  .status-box.ok {
    background: rgba(0, 166, 81, 0.12);
    border: 1px solid rgba(0, 166, 81, 0.35);
    color: #86efac;
  }

  /* Aide cookie dépliable */
  details.help-box {
    margin-top: 1rem;
    border-radius: 10px;
    border: 1px solid var(--border);
    background: rgba(2, 6, 23, 0.45);
    padding: 0.68rem 0.9rem;
    font-size: 0.82rem;
    color: var(--muted);
  }
  details.help-box summary {
    cursor: pointer;
    font-weight: 600;
    color: #cbd5e1;
  }
  details.help-box ol {
    margin-top: 0.6rem;
    padding-left: 1.2rem;
    display: flex;
    flex-direction: column;
    gap: 0.28rem;
  }
  code {
    background: rgba(148, 163, 184, 0.16);
    padding: 0.08rem 0.35rem;
    border-radius: 5px;
    font-size: 0.82em;
    color: #e2e8f0;
  }

  /* Étape 2 : Grille 2x2 des 4 actions */
  .mode-grid {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 0.85rem;
  }
  @media (max-width: 580px) { .mode-grid { grid-template-columns: 1fr; } }
  .mode-card {
    position: relative;
    text-align: left;
    padding: 1.15rem 1.2rem;
    border-radius: 14px;
    border: 1px solid var(--border);
    background: var(--surface-inset);
    color: var(--text);
    cursor: pointer;
    transition: border-color 0.18s ease, background 0.18s ease;
    display: flex;
    flex-direction: column;
    gap: 0.38rem;
  }
  .mode-card:hover {
    border-color: rgba(56, 189, 248, 0.55);
    background: rgba(0, 114, 188, 0.13);
  }
  .mode-card.active {
    background: rgba(0, 114, 188, 0.2);
    border-color: rgba(56, 189, 248, 0.72);
  }
  .mode-card-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
    font-weight: 800;
    font-size: 0.98rem;
  }
  .mode-tag {
    font-size: 0.72rem;
    font-weight: 700;
    padding: 0.12rem 0.5rem;
    border-radius: 999px;
    background: rgba(0, 114, 188, 0.2);
    color: #7dd3fc;
  }
  .mode-tag.green { background: rgba(0, 166, 81, 0.18); color: #86efac; }
  .mode-tag.orange { background: rgba(247, 148, 29, 0.18); color: #fdba74; }
  .mode-card-desc {
    font-size: 0.82rem;
    color: var(--muted);
    line-height: 1.45;
  }
  .help-tip-wrap {
    position: relative;
    display: inline-flex;
    align-items: center;
  }
  .help-q {
    width: 22px;
    height: 22px;
    border-radius: 50%;
    border: 1px solid rgba(148, 163, 184, 0.45);
    background: rgba(15, 23, 42, 0.95);
    color: #e2e8f0;
    font-size: 0.76rem;
    font-weight: 800;
    display: inline-grid;
    place-items: center;
    cursor: pointer;
    line-height: 1;
  }
  .help-q:hover, .help-q:focus { border-color: var(--unchk-sky); color: #fff; outline: none; }
  .help-popover {
    display: none;
    position: absolute;
    right: 0;
    top: calc(100% + 8px);
    width: 280px;
    max-width: calc(100vw - 3rem);
    padding: 0.78rem 0.9rem;
    border-radius: 10px;
    background: #0f172a;
    border: 1px solid rgba(56, 189, 248, 0.45);
    color: #e2e8f0;
    font-size: 0.79rem;
    font-weight: 400;
    line-height: 1.45;
    box-shadow: 0 14px 32px rgba(0, 0, 0, 0.6);
    z-index: 30;
  }
  .help-tip-wrap:hover .help-popover,
  .help-tip-wrap:focus-within .help-popover,
  .help-tip-wrap.is-open .help-popover {
    display: block;
  }

  /* Étape 3 : Filtres, cours, vidéos et dossier */
  .sem-bar {
    display: flex;
    gap: 0.45rem;
    flex-wrap: wrap;
    align-items: center;
    margin-bottom: 0.75rem;
  }
  .sem-btn {
    border: 1px solid var(--border);
    background: rgba(148, 163, 184, 0.08);
    color: var(--muted);
    border-radius: 999px;
    padding: 0.3rem 0.75rem;
    font-size: 0.79rem;
    font-weight: 600;
    cursor: pointer;
    font-family: inherit;
  }
  .sem-btn.active {
    background: rgba(0, 114, 188, 0.22);
    border-color: rgba(56, 189, 248, 0.55);
    color: #e0f2fe;
  }
  .toolbar {
    display: flex;
    gap: 0.55rem;
    flex-wrap: wrap;
    align-items: center;
    margin-bottom: 0.8rem;
  }
  .toolbar input { flex: 1; min-width: 180px; padding: 0.55rem 0.8rem; font-size: 0.86rem; }
  /* Guides illustrés (Étape 1) + lightbox */
  .guide-img-wrap {
    margin-top: 0.7rem;
    border-radius: 10px;
    overflow: hidden;
    border: 1px solid rgba(56, 189, 248, 0.25);
    background: #020617;
  }
  .guide-img {
    display: block;
    width: 100%;
    height: auto;
    cursor: zoom-in;
    transition: opacity 0.16s ease;
  }
  .guide-img:hover { opacity: 0.92; }
  .guide-caption {
    padding: 0.42rem 0.7rem;
    font-size: 0.74rem;
    color: var(--muted);
    background: rgba(15, 23, 42, 0.85);
    border-top: 1px solid var(--border);
  }
  .lightbox {
    position: fixed;
    inset: 0;
    z-index: 80;
    background: rgba(2, 6, 23, 0.88);
    backdrop-filter: blur(8px);
    display: none;
    place-items: center;
    padding: 1.25rem;
    cursor: zoom-out;
  }
  .lightbox.open { display: grid; }
  .lightbox img {
    max-width: min(1120px, 95vw);
    max-height: 88vh;
    border-radius: 12px;
    border: 1px solid rgba(56, 189, 248, 0.4);
    box-shadow: 0 24px 60px rgba(0, 0, 0, 0.7);
  }

  /* Grille de cartes Matières (style Moodle UN-CHK) */
  .course-grid {
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    gap: 0.9rem;
    max-height: 460px;
    overflow-y: auto;
    padding: 0.25rem 0.15rem 0.4rem;
    margin-bottom: 1rem;
  }
  @media (max-width: 820px) { .course-grid { grid-template-columns: repeat(2, 1fr); } }
  @media (max-width: 520px) { .course-grid { grid-template-columns: 1fr; } }

  .course-card {
    display: flex;
    flex-direction: column;
    border-radius: 13px;
    border: 1px solid var(--border);
    background: rgba(15, 23, 42, 0.84);
    overflow: hidden;
    transition: border-color 0.18s ease, box-shadow 0.18s ease;
  }
  .course-card:hover { border-color: rgba(56, 189, 248, 0.42); }
  .course-card.selected {
    border-color: rgba(56, 189, 248, 0.72);
    box-shadow: 0 0 0 1px rgba(56, 189, 248, 0.35);
  }
  .course-cover {
    position: relative;
    height: 76px;
    padding: 0.55rem 0.65rem;
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    cursor: pointer;
    background-size: 28px 28px;
  }
  .cov-0 {
    background-color: #0b5d9e;
    background-image: linear-gradient(135deg, rgba(255,255,255,0.12) 25%, transparent 25%, transparent 50%, rgba(255,255,255,0.12) 50%, rgba(255,255,255,0.12) 75%, transparent 75%);
  }
  .cov-1 {
    background-color: #048753;
    background-image: linear-gradient(45deg, rgba(255,255,255,0.12) 25%, transparent 25%, transparent 75%, rgba(255,255,255,0.12) 75%), linear-gradient(-45deg, rgba(0,0,0,0.12) 25%, transparent 25%, transparent 75%, rgba(0,0,0,0.12) 75%);
  }
  .cov-2 {
    background-color: #294662;
    background-image: linear-gradient(90deg, rgba(255,255,255,0.08) 1px, transparent 1px), linear-gradient(rgba(255,255,255,0.08) 1px, transparent 1px);
  }
  .cov-3 {
    background-color: #0277a8;
    background-image: repeating-linear-gradient(60deg, rgba(255,255,255,0.1) 0, rgba(255,255,255,0.1) 12px, transparent 12px, transparent 24px);
  }
  .cov-4 {
    background-color: #b4600e;
    background-image: linear-gradient(135deg, rgba(255,255,255,0.11) 25%, transparent 25%), linear-gradient(225deg, rgba(0,0,0,0.1) 25%, transparent 25%);
  }
  .course-cb-wrap {
    width: 24px;
    height: 24px;
    border-radius: 7px;
    background: rgba(2, 6, 23, 0.72);
    border: 1px solid rgba(255, 255, 255, 0.25);
    display: grid;
    place-items: center;
  }
  .course-cb-wrap input { width: 15px; height: 15px; accent-color: var(--unchk-sky); cursor: pointer; }
  .sem-badge {
    font-size: 0.7rem;
    font-weight: 700;
    padding: 0.14rem 0.48rem;
    border-radius: 6px;
    background: rgba(2, 6, 23, 0.72);
    color: #e0f2fe;
    border: 1px solid rgba(255, 255, 255, 0.18);
  }
  .course-card-body {
    padding: 0.75rem 0.85rem 0.8rem;
    display: flex;
    flex-direction: column;
    gap: 0.35rem;
    flex: 1;
  }
  .course-card-title {
    font-size: 0.9rem;
    font-weight: 700;
    color: #f8fafc;
    line-height: 1.35;
    cursor: pointer;
  }
  .course-card-ue {
    font-size: 0.76rem;
    color: var(--muted);
    line-height: 1.3;
  }
  .course-card-foot {
    margin-top: auto;
    padding-top: 0.5rem;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.45rem;
    flex-wrap: wrap;
  }
  .disk-pill {
    font-size: 0.7rem;
    font-weight: 700;
    padding: 0.14rem 0.5rem;
    border-radius: 999px;
  }
  .disk-pill.done {
    background: rgba(0, 166, 81, 0.16);
    border: 1px solid rgba(0, 166, 81, 0.35);
    color: #86efac;
  }
  .disk-pill.paused {
    background: rgba(247, 148, 29, 0.18);
    border: 1px solid rgba(247, 148, 29, 0.38);
    color: #fdba74;
  }
  .disk-pill.new {
    background: rgba(148, 163, 184, 0.12);
    border: 1px solid rgba(148, 163, 184, 0.22);
    color: #cbd5e1;
  }
  .local-path-line {
    font-size: 0.72rem;
    color: #86efac;
    word-break: break-all;
    line-height: 1.3;
  }

  /* Tuiles de chapitres (style 200902.png dans une matière) */
  .chapter-panel {
    margin-bottom: 1rem;
    padding: 1rem;
    border-radius: 13px;
    background: rgba(2, 6, 23, 0.55);
    border: 1px solid rgba(56, 189, 248, 0.3);
  }
  .chapter-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.65rem;
    flex-wrap: wrap;
    margin-bottom: 0.85rem;
  }
  .chapter-title-wrap { min-width: 0; }
  .chapter-course-name { font-size: 1rem; font-weight: 800; color: #f8fafc; }
  .chapter-course-ue { font-size: 0.78rem; color: var(--muted); }
  .chapter-grid {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 0.75rem;
    margin-bottom: 0.85rem;
  }
  @media (max-width: 820px) { .chapter-grid { grid-template-columns: repeat(2, 1fr); } }
  @media (max-width: 440px) { .chapter-grid { grid-template-columns: 1fr; } }
  .chapter-tile {
    display: flex;
    flex-direction: column;
    gap: 0.55rem;
    padding: 0.85rem 0.9rem;
    border-radius: 10px;
    background: rgba(15, 23, 42, 0.88);
    border: 1px solid var(--border);
    border-top: 3px solid var(--unchk-blue);
    cursor: pointer;
    transition: border-color 0.16s, background 0.16s;
    min-height: 118px;
  }
  .chapter-tile:hover { background: rgba(30, 41, 59, 0.85); }
  .chapter-tile.selected { border-color: rgba(56, 189, 248, 0.68); border-top-color: var(--unchk-sky); }
  .chapter-tile.is-done { border-top-color: var(--unchk-green); }
  .chapter-tile-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
  }
  .chapter-icon-box {
    min-width: 32px;
    height: 32px;
    padding: 0 0.4rem;
    border-radius: 7px;
    border: 2px solid rgba(148, 163, 184, 0.45);
    color: #cbd5e1;
    font-weight: 800;
    font-size: 0.88rem;
    display: inline-grid;
    place-items: center;
  }
  .chapter-tile.is-assign .chapter-icon-box { border-color: rgba(247, 148, 29, 0.6); color: #fdba74; }
  .chapter-tile.is-done .chapter-icon-box { border-color: rgba(0, 166, 81, 0.6); color: #86efac; }
  .chapter-tile-name {
    font-size: 0.86rem;
    font-weight: 700;
    color: #f1f5f9;
    line-height: 1.35;
  }
  .chapter-tile-foot {
    margin-top: auto;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.35rem;
    flex-wrap: wrap;
    font-size: 0.72rem;
    color: var(--muted);
  }

  /* Tableau Enregistrements BigBlueButton (style 201109.png) */
  .sub-panel {
    margin-bottom: 1rem;
    padding: 0.95rem 1rem;
    border-radius: 12px;
    background: rgba(2, 6, 23, 0.52);
    border: 1px solid var(--border);
  }
  .rec-table-wrap {
    max-height: 380px;
    overflow: auto;
    margin-top: 0.7rem;
    border: 1px solid rgba(148, 163, 184, 0.22);
    border-radius: 10px;
    background: rgba(15, 23, 42, 0.85);
  }
  table.rec-table {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.84rem;
    min-width: 620px;
  }
  table.rec-table thead th {
    position: sticky;
    top: 0;
    z-index: 2;
    text-align: left;
    padding: 0.65rem 0.78rem;
    font-size: 0.74rem;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: #e2e8f0;
    background: #0f172a;
    border-bottom: 1px solid rgba(148, 163, 184, 0.24);
    border-right: 1px solid rgba(148, 163, 184, 0.12);
    white-space: nowrap;
  }
  table.rec-table thead th:last-child { border-right: none; }
  table.rec-table tbody tr {
    border-bottom: 1px solid rgba(148, 163, 184, 0.14);
  }
  table.rec-table tbody tr:nth-child(even) { background: rgba(30, 41, 59, 0.26); }
  table.rec-table tbody tr:last-child { border-bottom: none; }
  table.rec-table tbody tr:hover { background: rgba(56, 189, 248, 0.08); }
  table.rec-table tbody tr.done-disk { opacity: 0.9; }
  table.rec-table td {
    padding: 0.68rem 0.78rem;
    vertical-align: middle;
    border-right: 1px solid rgba(148, 163, 184, 0.1);
  }
  table.rec-table td:last-child { border-right: none; }
  .col-nowrap { white-space: nowrap; }
  .video-scan-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.7rem;
    flex-wrap: wrap;
    margin-bottom: 0.85rem;
    padding: 0.65rem 0.9rem;
    border-radius: 10px;
    background: rgba(2, 6, 23, 0.55);
    border: 1px solid var(--border);
    font-size: 0.83rem;
    color: #cbd5e1;
  }
  .rec-title-cell { font-weight: 600; color: #f1f5f9; }
  .rec-course-sub { font-size: 0.74rem; color: var(--muted); margin-top: 0.14rem; }
  .rec-grp {
    display: inline-block;
    font-size: 0.7rem;
    font-weight: 700;
    padding: 0.08rem 0.42rem;
    border-radius: 6px;
    background: rgba(247, 148, 29, 0.18);
    color: #fdba74;
    margin-left: 0.35rem;
  }
  .rec-badge {
    display: inline-block;
    font-size: 0.71rem;
    font-weight: 700;
    padding: 0.14rem 0.5rem;
    border-radius: 999px;
    white-space: nowrap;
  }
  .rec-badge.new { background: rgba(0, 166, 81, 0.18); color: #86efac; }
  .rec-badge.paused { background: rgba(247, 148, 29, 0.2); color: #fdba74; }
  .rec-badge.disk { background: rgba(148, 163, 184, 0.16); color: #cbd5e1; }
  .tech-details {
    margin-top: 0.55rem;
    width: 100%;
    text-align: left;
    font-size: 0.78rem;
    color: var(--muted);
    background: rgba(2, 6, 23, 0.55);
    border: 1px solid rgba(239, 68, 68, 0.25);
    border-radius: 10px;
    padding: 0.55rem 0.8rem;
  }
  .tech-details summary { cursor: pointer; font-weight: 600; color: #fca5a5; }
  .tech-details pre {
    margin-top: 0.45rem;
    white-space: pre-wrap;
    word-break: break-word;
    font-family: "JetBrains Mono", Consolas, monospace;
    font-size: 0.74rem;
    color: #cbd5e1;
  }
  .report-wrap {
    margin-top: 0.65rem;
    width: 100%;
    text-align: left;
  }
  .report-trigger {
    display: inline-flex;
    align-items: center;
    gap: 0.45rem;
    padding: 0.46rem 0.9rem;
    border-radius: 9px;
    border: 1px solid rgba(247, 148, 29, 0.45);
    background: rgba(247, 148, 29, 0.12);
    color: #fed7aa;
    font-size: 0.82rem;
    font-weight: 600;
    cursor: pointer;
    transition: background 0.16s ease, border-color 0.16s ease, transform 0.12s ease;
  }
  .report-trigger:hover {
    background: rgba(247, 148, 29, 0.22);
    border-color: rgba(247, 148, 29, 0.75);
    transform: translateY(-1px);
  }
  .report-panel {
    display: none;
    margin-top: 0.55rem;
    padding: 0.75rem 0.85rem;
    border-radius: 10px;
    background: rgba(15, 23, 42, 0.85);
    border: 1px solid rgba(148, 163, 184, 0.24);
  }
  .report-panel.open { display: block; animation: stepFade 0.18s ease; }
  .report-panel-hint {
    font-size: 0.76rem;
    color: var(--muted);
    margin-bottom: 0.55rem;
    line-height: 1.4;
  }
  .report-btns {
    display: flex;
    flex-wrap: wrap;
    gap: 0.48rem;
  }
  .report-btn {
    padding: 0.42rem 0.78rem;
    border-radius: 8px;
    font-size: 0.8rem;
    font-weight: 600;
    cursor: pointer;
    border: 1px solid var(--border);
    background: rgba(30, 41, 59, 0.9);
    color: var(--text);
    transition: background 0.15s ease, border-color 0.15s ease, transform 0.12s ease;
  }
  .report-btn:hover { transform: translateY(-1px); }
  .report-btn.wa {
    border-color: rgba(37, 211, 102, 0.48);
    background: rgba(37, 211, 102, 0.14);
    color: #86efac;
  }
  .report-btn.wa:hover { background: rgba(37, 211, 102, 0.25); }
  .report-btn.mail {
    border-color: rgba(56, 189, 248, 0.45);
    background: rgba(56, 189, 248, 0.14);
    color: #bae6fd;
  }
  .report-btn.mail:hover { background: rgba(56, 189, 248, 0.24); }
  .report-btn.gmail {
    border-color: rgba(248, 113, 113, 0.42);
    background: rgba(248, 113, 113, 0.12);
    color: #fecaca;
  }
  .report-btn.gmail:hover { background: rgba(248, 113, 113, 0.22); }
  .report-btn.copy:hover { background: rgba(51, 65, 85, 0.95); }

  /* Bannières globales (Mise à jour GitHub + Annonces Bitox) */
  .notice-stack {
    display: flex;
    flex-direction: column;
    gap: 0.7rem;
    margin-bottom: 1.1rem;
  }
  .notice-stack:empty { display: none; margin-bottom: 0; }
  .notice-card {
    padding: 0.9rem 1.05rem;
    border-radius: 14px;
    border: 1px solid rgba(0, 166, 81, 0.42);
    background: linear-gradient(135deg, rgba(0, 166, 81, 0.14), rgba(15, 23, 42, 0.88));
    display: flex;
    flex-direction: column;
    gap: 0.55rem;
    animation: stepFade 0.2s ease;
  }
  .notice-card.info {
    border-color: rgba(56, 189, 248, 0.42);
    background: linear-gradient(135deg, rgba(14, 165, 233, 0.14), rgba(15, 23, 42, 0.88));
  }
  .notice-card.warning {
    border-color: rgba(247, 148, 29, 0.48);
    background: linear-gradient(135deg, rgba(247, 148, 29, 0.15), rgba(15, 23, 42, 0.88));
  }
  .notice-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
    flex-wrap: wrap;
  }
  .notice-title {
    font-size: 0.94rem;
    font-weight: 700;
    color: #f8fafc;
  }
  .notice-ver-pill {
    font-size: 0.72rem;
    font-weight: 700;
    padding: 0.15rem 0.55rem;
    border-radius: 999px;
    background: rgba(0, 166, 81, 0.22);
    color: #86efac;
  }
  .notice-msg {
    font-size: 0.84rem;
    color: #e2e8f0;
    line-height: 1.5;
    white-space: pre-line;
  }
  .notice-notes {
    margin: 0;
    padding-left: 1.15rem;
    font-size: 0.82rem;
    color: #cbd5e1;
    line-height: 1.48;
  }
  .notice-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem;
    align-items: center;
  }

  .footer-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.85rem;
    flex-wrap: wrap;
    margin-top: 1.4rem;
    padding-top: 0.85rem;
    border-top: 1px solid rgba(148, 163, 184, 0.14);
    font-size: 0.78rem;
    color: var(--muted);
  }
  .footer-bug-btn {
    padding: 0.36rem 0.8rem;
    border-radius: 999px;
    border: 1px solid rgba(247, 148, 29, 0.42);
    background: rgba(247, 148, 29, 0.1);
    color: #fed7aa;
    font-size: 0.78rem;
    font-weight: 600;
    cursor: pointer;
    transition: background 0.15s ease, border-color 0.15s ease, transform 0.12s ease;
  }
  .footer-bug-btn:hover {
    background: rgba(247, 148, 29, 0.22);
    border-color: rgba(247, 148, 29, 0.75);
    transform: translateY(-1px);
  }
  .opt-row {
    display: flex;
    flex-wrap: wrap;
    gap: 1rem;
    align-items: center;
  }
  .opt-check {
    display: inline-flex;
    align-items: center;
    gap: 0.45rem;
    font-size: 0.84rem;
    color: #e2e8f0;
    cursor: pointer;
  }
  .opt-check input { accent-color: var(--unchk-sky); }

  .dest-box {
    margin-bottom: 1.15rem;
    padding: 0.9rem 1rem;
    border-radius: 12px;
    background: rgba(2, 6, 23, 0.48);
    border: 1px solid var(--border);
  }
  .launch-row {
    display: flex;
    justify-content: flex-end;
    gap: 0.65rem;
    flex-wrap: wrap;
  }

  /* Étape 4 : Progression Avatar Bitox (interactif 3D + bulle wolof périodique) */
  .progress-hero {
    display: flex;
    flex-direction: column;
    align-items: center;
    text-align: center;
    padding: 0.6rem 0 0.4rem;
  }
  .avatar-hero-row {
    position: relative;
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 1.15rem;
    flex-wrap: wrap;
    margin-bottom: 0.95rem;
    perspective: 680px;
  }
  .avatar-fill-stage {
    position: relative;
    width: 176px;
    height: 176px;
    border-radius: 50%;
    background: radial-gradient(circle at 50% 60%, rgba(0, 114, 188, 0.18), rgba(2, 6, 23, 0.72) 72%);
    border: 1px solid rgba(56, 189, 248, 0.25);
    display: grid;
    place-items: center;
    overflow: hidden;
    transform-style: preserve-3d;
    transition: transform 0.14s ease-out, border-color 0.25s ease, box-shadow 0.25s ease;
    will-change: transform;
    --pct: 0%;
  }
  @media (prefers-reduced-motion: reduce) {
    .avatar-fill-stage { transform: none !important; transition: none; }
  }
  .wolof-bubble {
    max-width: 280px;
    text-align: left;
    padding: 0.8rem 0.95rem;
    border-radius: 14px;
    background: rgba(15, 23, 42, 0.94);
    border: 1px solid rgba(56, 189, 248, 0.45);
    box-shadow: 0 14px 32px rgba(0, 0, 0, 0.45);
    color: #e0f2fe;
    font-size: 0.84rem;
    line-height: 1.45;
    animation: stepFade 0.24s ease;
  }
  .wolof-bubble-who {
    font-size: 0.7rem;
    font-weight: 800;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--unchk-sky);
    margin-bottom: 0.28rem;
  }
  .wolof-bubble-foot {
    margin-top: 0.65rem;
    display: flex;
    justify-content: flex-end;
  }

  /* Modale de confirmation Quitter pendant un téléchargement */
  .modal-backdrop {
    position: fixed;
    inset: 0;
    z-index: 90;
    background: rgba(2, 6, 23, 0.84);
    backdrop-filter: blur(8px);
    display: none;
    place-items: center;
    padding: 1.15rem;
  }
  .modal-backdrop.open { display: grid; }
  .modal-card {
    width: 100%;
    max-width: 480px;
    background: #0f172a;
    border: 1px solid rgba(56, 189, 248, 0.35);
    border-radius: 16px;
    padding: 1.4rem 1.45rem;
    box-shadow: 0 24px 60px rgba(0, 0, 0, 0.65);
  }
  .modal-title {
    font-size: 1.08rem;
    font-weight: 800;
    color: #f8fafc;
    margin-bottom: 0.45rem;
  }
  .modal-text {
    font-size: 0.87rem;
    color: #cbd5e1;
    line-height: 1.5;
    margin-bottom: 1.1rem;
  }
  .modal-btns {
    display: flex;
    flex-wrap: wrap;
    gap: 0.55rem;
    justify-content: flex-end;
  }
  .avatar-fill-stage.is-done {
    border-color: rgba(0, 166, 81, 0.55);
    box-shadow: 0 0 32px rgba(0, 166, 81, 0.18);
  }
  .avatar-fill-stage.is-paused {
    border-color: rgba(247, 148, 29, 0.55);
  }
  .avatar-layer {
    position: absolute;
    inset: 8px;
    width: calc(100% - 16px);
    height: calc(100% - 16px);
    object-fit: contain;
    user-select: none;
    pointer-events: none;
  }
  .avatar-base {
    filter: grayscale(1) brightness(0.32) contrast(1.1);
    opacity: 0.78;
  }
  .avatar-color {
    clip-path: inset(calc(100% - var(--pct)) 0 0 0);
    transition: clip-path 0.28s ease-out;
  }
  .avatar-waterline {
    position: absolute;
    left: 10px;
    right: 10px;
    height: 2px;
    bottom: calc(8px + (160px * var(--pct-num, 0) / 100));
    background: linear-gradient(90deg, transparent, var(--unchk-sky), #7dd3fc, transparent);
    box-shadow: 0 0 10px var(--unchk-sky);
    opacity: 0;
    transition: bottom 0.28s ease-out, opacity 0.2s;
    pointer-events: none;
  }
  .avatar-fill-stage.is-running .avatar-waterline { opacity: 0.9; }
  .pct-big {
    font-size: 1.75rem;
    font-weight: 800;
    letter-spacing: -0.02em;
    color: #f8fafc;
    margin-bottom: 0.25rem;
  }
  .compact-summary {
    font-size: 0.88rem;
    color: #cbd5e1;
    max-width: 100%;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    margin-bottom: 1rem;
  }
  .compact-actions {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 0.65rem;
    flex-wrap: wrap;
    margin-bottom: 0.5rem;
  }

  /* Tiroir Détails dépliable : Data-Avatar animé + Bulle + Mini-barres + Logs */
  .details-drawer {
    display: none;
    margin-top: 1.25rem;
    padding-top: 1.25rem;
    border-top: 1px solid var(--border);
  }
  .details-drawer.open { display: block; animation: stepFade 0.2s ease; }

  .data-avatar-card {
    display: grid;
    grid-template-columns: auto 1fr;
    gap: 1.15rem;
    align-items: center;
    padding: 1rem 1.1rem;
    border-radius: 14px;
    background: rgba(2, 6, 23, 0.78);
    border: 1px solid rgba(56, 189, 248, 0.22);
    margin-bottom: 1rem;
  }
  @media (max-width: 640px) {
    .data-avatar-card { grid-template-columns: 1fr; justify-items: center; }
  }
  .data-avatar-canvas {
    display: block;
    width: 320px;
    max-width: 100%;
    height: auto;
    border-radius: 10px;
    user-select: none;
  }

  .speech-bubble {
    position: relative;
    padding: 0.85rem 1rem;
    border-radius: 14px;
    background: rgba(15, 23, 42, 0.92);
    border: 1px solid rgba(56, 189, 248, 0.36);
    color: #e0f2fe;
    font-size: 0.88rem;
    line-height: 1.5;
  }
  .speech-bubble-who {
    font-size: 0.72rem;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--unchk-sky);
    margin-bottom: 0.25rem;
  }
  .speech-caret {
    display: inline-block;
    width: 7px;
    height: 1em;
    margin-left: 2px;
    vertical-align: -2px;
    background: var(--unchk-sky);
    animation: blink 0.9s steps(1) infinite;
  }
  @keyframes blink { 50% { opacity: 0; } }

  .transfers-list {
    display: flex;
    flex-direction: column;
    gap: 0.55rem;
    margin-bottom: 0.9rem;
  }
  .queue-list {
    display: flex;
    flex-direction: column;
    gap: 0.35rem;
    margin-bottom: 0.9rem;
  }
  .queue-list:empty { display: none; margin-bottom: 0; }
  .queue-head {
    font-size: 0.74rem;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    color: var(--muted);
    margin-bottom: 0.15rem;
  }
  .queue-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.65rem;
    padding: 0.45rem 0.7rem;
    border-radius: 9px;
    background: rgba(15, 23, 42, 0.52);
    border: 1px solid rgba(148, 163, 184, 0.14);
    font-size: 0.81rem;
    color: var(--text);
  }
  .queue-row.active {
    border-color: rgba(56, 189, 248, 0.45);
    background: rgba(14, 165, 233, 0.1);
  }
  .queue-row-name {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    min-width: 0;
  }
  .queue-badge {
    flex-shrink: 0;
    font-size: 0.71rem;
    font-weight: 700;
    padding: 0.15rem 0.5rem;
    border-radius: 999px;
    white-space: nowrap;
  }
  .queue-badge.active { background: rgba(56, 189, 248, 0.2); color: #7dd3fc; }
  .queue-badge.pending { background: rgba(148, 163, 184, 0.16); color: #cbd5e1; }
  .queue-badge.done { background: rgba(34, 197, 94, 0.2); color: #86efac; }
  .queue-badge.skipped { background: rgba(34, 197, 94, 0.14); color: #a7f3d0; }
  .queue-badge.error { background: rgba(239, 68, 68, 0.2); color: #fca5a5; }
  .transfer-item {
    padding: 0.65rem 0.85rem;
    border-radius: 10px;
    background: rgba(15, 23, 42, 0.72);
    border: 1px solid var(--border);
    font-size: 0.82rem;
  }
  .transfer-item-top {
    display: flex;
    justify-content: space-between;
    gap: 0.5rem;
    margin-bottom: 0.35rem;
    color: #e2e8f0;
  }
  .mini-bar-bg {
    height: 6px;
    border-radius: 999px;
    background: rgba(148, 163, 184, 0.16);
    overflow: hidden;
  }
  .mini-bar-fill {
    height: 100%;
    border-radius: 999px;
    background: linear-gradient(90deg, var(--unchk-blue), var(--unchk-green));
    transition: width 0.25s ease;
  }

  .log-list {
    max-height: 220px;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 0.42rem;
  }
  .log-row {
    display: flex;
    justify-content: space-between;
    gap: 0.6rem;
    flex-wrap: wrap;
    padding: 0.5rem 0.78rem;
    border-radius: 8px;
    font-size: 0.81rem;
    background: rgba(0, 166, 81, 0.09);
    border: 1px solid rgba(0, 166, 81, 0.22);
    color: #e2e8f0;
  }
  .log-row.err {
    background: rgba(239, 68, 68, 0.12);
    border-color: rgba(239, 68, 68, 0.3);
    color: #fca5a5;
  }
  .log-row.info {
    background: rgba(148, 163, 184, 0.08);
    border-color: rgba(148, 163, 184, 0.18);
  }

  .post-actions {
    display: none;
    margin-top: 1.25rem;
    padding-top: 1.15rem;
    border-top: 1px solid var(--border);
    flex-direction: column;
    align-items: center;
    gap: 0.85rem;
  }
  .post-actions.show { display: flex; }
  .post-btns {
    display: flex;
    gap: 0.6rem;
    flex-wrap: wrap;
    justify-content: center;
  }

  /* Mode veille (dans Étape 4) */
  .watch-stats {
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    gap: 0.65rem;
    margin: 1rem 0;
  }
  @media (max-width: 520px) { .watch-stats { grid-template-columns: 1fr; } }
  .stat-tile {
    padding: 0.75rem 0.85rem;
    border-radius: 10px;
    background: var(--surface-inset);
    border: 1px solid var(--border);
  }
  .stat-k { font-size: 0.74rem; color: var(--muted); }
  .stat-v { font-size: 1.1rem; font-weight: 800; color: #f8fafc; margin-top: 0.15rem; }

  .hidden { display: none !important; }
  footer {
    text-align: center;
    margin-top: 2rem;
    font-size: 0.77rem;
    color: var(--muted);
  }
</style>
</head>
<body>
<canvas id="bg-canvas"></canvas>
<div class="container">
  <header>
    <div class="brand">
      <div class="logo-badge">UN</div>
      <div>
        <h1>unchk-offline</h1>
        <div class="subtitle">v__VERSION__ : Sauvegarde hors-ligne Moodle UN-CHK</div>
      </div>
    </div>
    <div class="header-right">
      <div class="pill"><span class="pill-dot"></span> 100 % local</div>
      <button type="button" class="btn btn-ghost btn-sm" id="btn-quit">Quitter</button>
    </div>
  </header>

  <nav class="stepper" aria-label="Étapes">
    <div class="step-pill active" id="pill-step-1"><span class="step-idx">1</span> Connexion</div>
    <div class="step-pill" id="pill-step-2"><span class="step-idx">2</span> Action</div>
    <div class="step-pill" id="pill-step-3"><span class="step-idx">3</span> Sélection</div>
    <div class="step-pill" id="pill-step-4"><span class="step-idx">4</span> Transfert</div>
  </nav>

  <div class="notice-stack" id="global-notices" aria-live="polite"></div>

  <!-- ÉTAPE 1 : CONNEXION -->
  <section class="wizard-step is-active" id="step-1">
    <div class="card card-narrow">
      <div class="card-heading">Connexion à Moodle UN-CHK</div>
      <p class="card-sub">Choisis ta promo et ta filière, puis colle ton cookie temporaire <code>MoodleSession</code>.</p>

      <div class="grid-2">
        <div class="field">
          <label class="field-label" for="promo-select">Ta promo</label>
          <select id="promo-select" class="select-input"></select>
        </div>
        <div class="field">
          <label class="field-label" for="filiere-select">Ta filière</label>
          <select id="filiere-select" class="select-input"></select>
        </div>
      </div>

      <div class="platform-banner hidden" id="platform-banner">
        <span id="platform-banner-text"></span>
        <button type="button" class="link-btn" id="btn-edit-url">Modifier l'adresse</button>
      </div>

      <div class="field hidden" id="url-field-wrap">
        <label class="field-label" for="moodle-url">Adresse de ta plateforme Moodle</label>
        <input type="text" id="moodle-url" placeholder="https://xxxxx.unchk.sn" autocomplete="off" />
        <div class="hint">ENT -> Formation -> Plateformes de formation -> lien vert. Elle sera mémorisée sur ton PC.</div>
      </div>

      <div class="field">
        <label class="field-label" for="moodle-session">Cookie temporaire MoodleSession</label>
        <div class="input-row">
          <input type="password" id="moodle-session" placeholder="Colle ici la valeur de MoodleSession" autocomplete="off" />
          <button type="button" class="btn btn-ghost btn-sm" id="btn-toggle-session">Afficher</button>
        </div>
        <div class="hint">Stocké uniquement en mémoire le temps de cette fenêtre, jamais écrit sur disque.</div>
      </div>

      <button type="button" class="btn btn-primary btn-full" id="btn-connect">Se connecter</button>
      <div class="status-box" id="connect-status"></div>

      <details class="help-box" id="guide-url-box">
        <summary>Comment trouver l'adresse de ta plateforme Moodle (guide illustré)</summary>
        <ol>
          <li>Connecte-toi à ton ENT UN-CHK (<code>https://ent.unchk.sn</code>).</li>
          <li>Dans le menu de gauche, clique sur <strong>Formation</strong> (repère 1) puis sur <strong>Plateformes de formation</strong> (repère 2).</li>
          <li>Clique sur le lien en vert de ta filière et promo (repère 3) pour ouvrir Moodle.</li>
          <li>Copie l'adresse qui s'affiche dans la barre du haut (ex. <code>https://istne0fgp135.unchk.sn</code>) et colle-la ci-dessus.</li>
        </ol>
        <div class="guide-img-wrap">
          <img src="/assets/guide-ent.png" class="guide-img" id="img-guide-ent" alt="Guide ENT : Formation, Plateformes de formation, Lien vert" />
          <div class="guide-caption">Clique sur l'image pour l'agrandir.</div>
        </div>
      </details>

      <details class="help-box" id="guide-cookie-box">
        <summary>Comment copier ton cookie MoodleSession en 10 secondes (guide illustré)</summary>
        <ol>
          <li>Ouvre ta plateforme Moodle UN-CHK (pas l'ENT) et vérifie que tu es connecté.</li>
          <li>Fais <strong>Clic droit n'importe où sur la page -> Inspecter</strong> (ou appuie sur <code>F12</code> / <code>Fn + F12</code>).</li>
          <li>Clique sur l'onglet <strong>Application</strong> (Chrome, Edge, Brave ; repère 1) ou <strong>Stockage</strong> (Firefox).</li>
          <li>Déroule <strong>Cookies</strong> à gauche puis clique sur l'adresse <code>https://...unchk.sn</code> (repère 2).</li>
          <li>Repère la ligne <code>MoodleSession</code>, double-clique sur sa <strong>Valeur</strong> (repère 3), fais <code>Ctrl + C</code> puis colle-la ci-dessus.</li>
        </ol>
        <div class="guide-img-wrap">
          <img src="/assets/guide-cookie.png" class="guide-img" id="img-guide-cookie" alt="Guide MoodleSession : Application, Cookies, copier la valeur" />
          <div class="guide-caption">Clique sur l'image pour l'agrandir.</div>
        </div>
      </details>
    </div>
  </section>

  <!-- ÉTAPE 2 : CHOIX DE L'ACTION -->
  <section class="wizard-step" id="step-2">
    <div class="card">
      <div class="card-top-bar">
        <button type="button" class="btn btn-ghost btn-sm" id="btn-back-to-1">Retour</button>
        <div class="session-chip" id="connected-chip">Connecté</div>
      </div>
      <div class="card-heading">Que veux-tu faire ?</div>
      <p class="card-sub">Choisis ton action pour passer à la sélection de tes matières.</p>

      <div class="info-strip hidden" id="filiere-info-banner"></div>

      <div class="platform-banner unknown hidden" id="paused-resume-banner">
        <span id="paused-resume-text">Tu as un téléchargement en pause prêt à reprendre.</span>
        <div class="post-btns" style="gap:0.45rem;">
          <button type="button" class="btn btn-success btn-sm" id="btn-resume-saved">Reprendre maintenant</button>
          <button type="button" class="btn btn-ghost btn-sm" id="btn-clear-saved">Ignorer</button>
        </div>
      </div>

      <div class="platform-banner hidden" id="github-propose-banner">
        <span>Cette plateforme n'est pas encore dans le menu officiel UN-CHK.</span>
        <a id="github-propose-link" href="#" target="_blank" rel="noopener noreferrer" class="link-btn">La proposer sur GitHub (optionnel)</a>
      </div>

      <div class="mode-grid">
        <button type="button" class="mode-card" id="mode-courses">
          <div class="mode-card-head">
            <span>Mes cours</span>
            <span class="mode-tag">Documents</span>
          </div>
          <div class="mode-card-desc">Télécharge uniquement les supports de cours (PDF, livres hors-ligne, exercices, pages HTML).</div>
        </button>

        <button type="button" class="mode-card" id="mode-videos">
          <div class="mode-card-head">
            <span>Mes vidéos de TD</span>
            <span class="mode-tag orange">Séance par séance</span>
          </div>
          <div class="mode-card-desc">Liste les séances BigBlueButton disponibles et range chaque vidéo dans Enregistrements/CM ou GRP.</div>
        </button>

        <button type="button" class="mode-card" id="mode-both">
          <div class="mode-card-head">
            <span>Cours + Vidéos</span>
            <span class="mode-tag green">Complet</span>
          </div>
          <div class="mode-card-desc">Sauvegarde d'un seul coup tous les supports et tous les enregistrements vidéo des cours choisis.</div>
        </button>

        <div class="mode-card" id="mode-watch" role="button" tabindex="0">
          <div class="mode-card-head">
            <span>Mode veille vidéo</span>
            <span class="help-tip-wrap" id="watch-tip-wrap">
              <button type="button" class="help-q" id="btn-watch-tip" aria-label="Explication du mode veille">?</button>
              <span class="help-popover" role="tooltip">
                Surveille tes salles BigBlueButton tant que ton ordinateur reste allumé et télécharge automatiquement chaque nouvelle vidéo dès qu'elle apparaît (session Moodle valide environ 8 h).
              </span>
            </span>
          </div>
          <div class="mode-card-desc">Vérifie régulièrement tes salles en arrière-plan et télécharge chaque nouveau cours magistral ou TD.</div>
        </div>
      </div>
    </div>
  </section>

  <!-- ÉTAPE 3 : SÉLECTION DES COURS / VIDÉOS + DOSSIER -->
  <section class="wizard-step" id="step-3">
    <div class="card">
      <div class="card-top-bar">
        <button type="button" class="btn btn-ghost btn-sm" id="btn-back-to-2">Retour</button>
        <div class="session-chip" id="step3-mode-chip">Mode : Mes cours</div>
      </div>
      <div class="card-heading" id="step3-title">Choisis tes cours</div>
      <p class="card-sub" id="step3-sub">Filtre par semestre puis coche les matières concernées.</p>

      <div class="info-strip">
        Un cours ou un enregistrement déjà présent dans ton dossier ne sera pas retéléchargé ; son chemin exact sur ton PC s'affiche ci-dessous.
      </div>

      <div class="sem-bar hidden" id="level-bar"></div>
      <div class="sem-bar hidden" id="semester-bar"></div>

      <div id="courses-grid-wrap">
        <div class="toolbar">
          <input type="text" id="search-input" placeholder="Filtrer par matière ou UE..." autocomplete="off" />
          <button type="button" class="btn btn-ghost btn-sm" id="btn-check-all">Tout cocher</button>
          <button type="button" class="btn btn-ghost btn-sm" id="btn-uncheck-all">Tout décocher</button>
          <span class="hint" id="selected-count">0 sélectionnée(s)</span>
        </div>

        <div class="course-grid" id="course-list"></div>
      </div>

      <!-- Vue intérieure d'une matière : tuiles de chapitres (style Moodle) -->
      <div class="chapter-panel hidden" id="chapter-panel">
        <div class="chapter-head">
          <div class="chapter-title-wrap">
            <div class="chapter-course-name" id="chapter-course-name"></div>
            <div class="chapter-course-ue" id="chapter-course-ue"></div>
          </div>
          <div class="post-btns" style="justify-content:flex-end;">
            <button type="button" class="btn btn-ghost btn-sm" id="btn-chap-back">Retour aux matières</button>
            <button type="button" class="btn btn-ghost btn-sm" id="btn-chap-all">Tout cocher</button>
            <button type="button" class="btn btn-ghost btn-sm" id="btn-chap-none">Tout décocher</button>
            <button type="button" class="btn btn-primary btn-sm" id="btn-chap-dl-all">Tout télécharger cette matière</button>
          </div>
        </div>
        <div class="status-box" id="chapter-status"></div>
        <div class="chapter-grid" id="chapter-grid"></div>
      </div>

      <!-- Options contextuelles : Cours / Cours + Vidéos -->
      <div class="sub-panel hidden" id="panel-opts-sync">
        <div class="opt-row">
          <label class="opt-check"><input type="checkbox" id="opt-inline-img" checked /> Inclure les images dans les pages HTML</label>
          <label class="opt-check hidden" id="wrap-opt-chat"><input type="checkbox" id="opt-chat" checked /> Sauvegarder le chat des séances (.md)</label>
        </div>
      </div>

      <!-- Barre de statut vidéo (visible en mode Mes vidéos de TD sur la grille matières) -->
      <div class="video-scan-bar hidden" id="video-scan-bar">
        <span id="video-scan-summary">Clique sur une matière pour afficher le tableau de ses enregistrements.</span>
        <div class="opt-row" style="gap:0.65rem;">
          <label class="opt-check"><input type="checkbox" id="opt-chat-video" checked /> Chat (.md)</label>
          <button type="button" class="btn btn-ghost btn-sm" id="btn-scan-videos">Actualiser les vidéos</button>
        </div>
      </div>

      <!-- Vue intérieure d'une matière : tableau des enregistrements BBB (style 201109.png) -->
      <div class="chapter-panel hidden" id="video-course-panel">
        <div class="chapter-head">
          <div class="chapter-title-wrap">
            <div class="chapter-course-name" id="video-course-name"></div>
            <div class="chapter-course-ue" id="video-course-ue"></div>
          </div>
          <div class="post-btns" style="justify-content:flex-end;">
            <button type="button" class="btn btn-ghost btn-sm" id="btn-vid-back">Retour aux matières</button>
            <button type="button" class="btn btn-ghost btn-sm" id="btn-rec-new">Cocher nouvelles</button>
            <button type="button" class="btn btn-ghost btn-sm" id="btn-rec-all">Tout cocher</button>
            <button type="button" class="btn btn-success btn-sm hidden" id="btn-rec-dl-all-new">Tout télécharger (nouvelles)</button>
          </div>
        </div>
        <div class="status-box" id="scan-status"></div>
        <div class="rec-table-wrap hidden" id="rec-list">
          <table class="rec-table">
            <thead>
              <tr>
                <th style="width:36px;"><input type="checkbox" id="rec-check-master" aria-label="Tout sélectionner" /></th>
                <th>Statut</th>
                <th>Séance</th>
                <th>Date</th>
                <th>Durée</th>
                <th style="text-align:right;">Action</th>
              </tr>
            </thead>
            <tbody id="rec-tbody"></tbody>
          </table>
        </div>
      </div>

      <!-- Panneau Mode veille -->
      <div class="sub-panel hidden" id="panel-opts-watch">
        <div class="opt-row">
          <label class="field-label" for="watch-interval" style="margin:0;">Fréquence de vérification :</label>
          <select id="watch-interval" class="select-input" style="width:auto;">
            <option value="15">Toutes les 15 minutes</option>
            <option value="25" selected>Toutes les 25 minutes (recommandé)</option>
            <option value="45">Toutes les 45 minutes</option>
            <option value="60">Toutes les 60 minutes</option>
          </select>
          <label class="opt-check"><input type="checkbox" id="opt-chat-watch" checked /> Sauvegarder le chat (.md)</label>
        </div>
      </div>

      <!-- Dossier de destination (en bas, juste avant de lancer) -->
      <div class="dest-box">
        <label class="field-label" for="output-dir">Dossier de destination sur ton PC</label>
        <div class="input-row">
          <input type="text" id="output-dir" value="__DEFAULT_OUTPUT__" />
          <button type="button" class="btn btn-ghost btn-sm" id="btn-pick-folder">Parcourir...</button>
        </div>
        <div class="hint">Les enregistrements sont classés automatiquement dans Enregistrements/CM et Enregistrements/GRP-x.</div>
      </div>

      <div class="status-box" id="step3-status"></div>
      <div class="launch-row">
        <button type="button" class="btn btn-ghost hidden" id="btn-launch-all">Tout télécharger (tous les cours affichés)</button>
        <button type="button" class="btn btn-success" id="btn-launch">Lancer le téléchargement</button>
      </div>
    </div>
  </section>

  <!-- ÉTAPE 4 : TRANSFERT / VEILLE -->
  <section class="wizard-step" id="step-4">
    <div class="card">
      <!-- Sous-vue Téléchargement -->
      <div id="view-download">
        <div class="progress-hero">
          <div class="avatar-hero-row">
            <div class="avatar-fill-stage is-running" id="avatar-fill-stage">
              <img class="avatar-layer avatar-base" id="avatar-img-base" alt="Silhouette Bitox" />
              <img class="avatar-layer avatar-color" id="avatar-img-color" alt="Progression Bitox" />
              <div class="avatar-waterline"></div>
            </div>
            <div class="wolof-bubble hidden" id="wolof-bubble" role="status">
              <div class="wolof-bubble-who">Bitox</div>
              <div>So amé ben problem rek, def ma signe si email bi : <strong>bitoxou@gmail.com</strong> ok ?</div>
              <div class="wolof-bubble-foot">
                <button type="button" class="btn btn-primary btn-sm" id="btn-wolof-ok">wa ok bakna</button>
              </div>
            </div>
          </div>
          <div class="pct-big" id="pct-label">0 %</div>
          <div class="compact-summary" id="compact-summary">Préparation du transfert...</div>
          <div class="compact-actions">
            <button type="button" class="btn btn-danger btn-sm" id="btn-cancel-dl">Mettre en pause</button>
            <button type="button" class="btn btn-ghost btn-sm" id="btn-toggle-details">Voir les détails</button>
          </div>
        </div>

        <!-- Tiroir Détails (replié par défaut) -->
        <div class="details-drawer" id="details-drawer">
          <div class="data-avatar-card">
            <canvas class="data-avatar-canvas" id="data-avatar-canvas" width="340" height="260" aria-hidden="true"></canvas>
            <div class="speech-bubble">
              <div class="speech-bubble-who">Bitox</div>
              <span id="speech-bubble-text"></span><span class="speech-caret" id="speech-caret"></span>
            </div>
          </div>
          <div class="transfers-list" id="active-transfers-list"></div>
          <div class="queue-list" id="queue-list"></div>
          <div class="log-list" id="course-log"></div>
        </div>

        <!-- Menu post-action (ne ferme jamais tout seul) -->
        <div class="post-actions" id="post-download-actions">
          <div class="status-box show ok" id="done-banner" style="margin:0; width:100%; text-align:center;"></div>
          <div id="error-tech-box" style="width:100%;"></div>
          <div class="post-btns">
            <button type="button" class="btn btn-success hidden" id="btn-resume-dl">Reprendre le téléchargement</button>
            <button type="button" class="btn btn-primary" id="btn-another-action">Autre action</button>
            <button type="button" class="btn btn-ghost" id="btn-open-folder">Ouvrir le dossier</button>
            <button type="button" class="btn btn-ghost" id="btn-post-watch">Mode veille</button>
            <button type="button" class="btn btn-danger" id="btn-post-quit">Quitter</button>
          </div>
        </div>
      </div>

      <!-- Sous-vue Mode Veille -->
      <div id="view-watch" class="hidden">
        <div class="card-top-bar">
          <div class="card-heading" style="margin:0;">Mode veille BigBlueButton</div>
          <span class="pill" id="watch-state-pill">Veille active</span>
        </div>
        <p class="card-sub" id="watch-sub-line">Surveillance locale active tant que ton PC reste allumé.</p>

        <div class="watch-stats">
          <div class="stat-tile"><div class="stat-k">Prochain scan</div><div class="stat-v" id="watch-countdown">--:--</div></div>
          <div class="stat-tile"><div class="stat-k">Vidéos récupérées</div><div class="stat-v" id="watch-total">0</div></div>
          <div class="stat-tile"><div class="stat-k">Passages effectués</div><div class="stat-v" id="watch-cycle">0</div></div>
        </div>

        <div class="transfer-item hidden" id="watch-video-box" style="margin-bottom: 1rem;">
          <div class="transfer-item-top">
            <span id="watch-video-name">Vidéo en cours</span>
            <span id="watch-video-stats"></span>
          </div>
          <div class="mini-bar-bg"><div class="mini-bar-fill" id="watch-video-bar" style="width:0%"></div></div>
        </div>

        <div class="post-btns" style="justify-content:flex-start; margin-bottom:1rem;">
          <button type="button" class="btn btn-primary btn-sm" id="btn-watch-now">Vérifier maintenant</button>
          <button type="button" class="btn btn-danger btn-sm" id="btn-watch-stop">Arrêter la veille</button>
          <button type="button" class="btn btn-ghost btn-sm" id="btn-watch-folder">Ouvrir le dossier</button>
          <button type="button" class="btn btn-ghost btn-sm hidden" id="btn-watch-another">Autre action</button>
        </div>

        <div class="log-list" id="watch-log"></div>
      </div>
    </div>
  </section>

  <footer class="footer-bar">
    <span>unchk-offline v__VERSION__ : 100 % local sur 127.0.0.1, aucun mot de passe demandé, aucun cookie écrit sur disque.</span>
    <button type="button" class="footer-bug-btn" id="btn-global-bug">Signaler un bug</button>
  </footer>
</div>

<div class="lightbox" id="img-lightbox" role="dialog" aria-modal="true" aria-label="Aperçu du guide">
  <img id="img-lightbox-pic" alt="Aperçu agrandi" />
</div>

<div class="modal-backdrop" id="bug-modal" role="dialog" aria-modal="true" aria-labelledby="bug-modal-title">
  <div class="modal-card">
    <div class="modal-title" id="bug-modal-title">Signaler un bug à Bitox</div>
    <div class="modal-text">
      Choisis comment envoyer ton message. Ta promo, ta filière, ta plateforme et l'étape en cours sont déjà pré-remplies (ton cookie et tes dossiers personnels ne sont jamais inclus). Il ne te reste qu'à expliquer le souci.
    </div>
    <div class="report-btns" style="margin-bottom:0.9rem;">
      <button type="button" class="report-btn wa" id="btn-bug-wa">WhatsApp (+221 78 680 01 12)</button>
      <button type="button" class="report-btn mail" id="btn-bug-mail">Email (Bitoxou@gmail.com)</button>
      <button type="button" class="report-btn gmail" id="btn-bug-gmail">Gmail Web</button>
      <button type="button" class="report-btn copy" id="btn-bug-copy">Copier le message</button>
    </div>
    <div class="modal-btns">
      <button type="button" class="btn btn-ghost btn-sm" id="btn-bug-close">Fermer</button>
    </div>
  </div>
</div>

<div class="modal-backdrop" id="quit-modal" role="dialog" aria-modal="true" aria-labelledby="quit-modal-title">
  <div class="modal-card">
    <div class="modal-title" id="quit-modal-title">Téléchargement en cours</div>
    <div class="modal-text" id="quit-modal-text">
      Un téléchargement est actuellement en cours. Si tu mets en pause, tes données déjà reçues (.part) sont sauvegardées pour reprendre exactement ici plus tard quand tu relanceras le programme.
    </div>
    <div class="modal-btns">
      <button type="button" class="btn btn-success btn-sm" id="btn-quit-pause">Mettre en pause et quitter</button>
      <button type="button" class="btn btn-danger btn-sm" id="btn-quit-force">Quitter quand même</button>
      <button type="button" class="btn btn-ghost btn-sm" id="btn-quit-stay">Rester</button>
    </div>
  </div>
</div>

<script nonce="__CSP_NONCE__">
(function() {
  "use strict";

  const APP_TOKEN = "__APP_TOKEN__";
  const INITIAL_CONFIG = __INITIAL_CONFIG__;
  const $ = (id) => document.getElementById(id);

  // État global de l'assistant
  let currentStep = 1;
  let connectedInfo = null;
  let allCourses = [];
  let currentIds = new Set();
  let selectedMode = "courses"; // courses | videos | both | watch
  let activeLevel = "ALL";
  let activeSemester = "current";
  let scannedRecs = [];
  let videosByCourse = new Map(); // courseId -> Array<rec>
  let videosScannedIds = new Set();
  let videosScanInFlight = false;
  let openChapterCourse = null; // { course, sections }
  let openVideoCourse = null;   // course object
  let detailsOpen = false;
  let pollTimer = null;
  let watchPollTimer = null;
  let dataAnimTimer = null;
  let dataTick = 0;
  let lastStatusSnap = null;
  let lastLaunchPayload = null;
  let isBusyTransfer = false;

  // ---------- Fond géométrique discret (Canvas léger) ----------
  const canvas = $("bg-canvas");
  const ctx = canvas.getContext("2d");
  let particles = [];
  function resizeCanvas() {
    canvas.width = window.innerWidth;
    canvas.height = window.innerHeight;
  }
  function initParticles() {
    const colors = ["#0072bc", "#00a651", "#f7941d"];
    particles = Array.from({ length: 24 }, (_, i) => ({
      x: Math.random() * canvas.width,
      y: Math.random() * canvas.height,
      vx: (Math.random() - 0.5) * 0.25,
      vy: (Math.random() - 0.5) * 0.25,
      r: 1.4 + Math.random() * 1.6,
      c: colors[i % colors.length],
    }));
  }
  function drawBg() {
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    for (const p of particles) {
      p.x = (p.x + p.vx + canvas.width) % canvas.width;
      p.y = (p.y + p.vy + canvas.height) % canvas.height;
      ctx.beginPath();
      ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2);
      ctx.fillStyle = p.c;
      ctx.globalAlpha = 0.25;
      ctx.fill();
    }
    ctx.globalAlpha = 1;
    requestAnimationFrame(drawBg);
  }
  resizeCanvas();
  initParticles();
  window.addEventListener("resize", resizeCanvas);
  requestAnimationFrame(drawBg);

  // ---------- Utilitaires HTTP locaux sécurisés ----------
  async function apiPost(path, payload) {
    const res = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-App-Token": APP_TOKEN },
      body: JSON.stringify(payload || {}),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || ("Erreur HTTP " + res.status));
    return data;
  }
  async function apiGet(path) {
    const res = await fetch(path, { headers: { "X-App-Token": APP_TOKEN } });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || ("Erreur HTTP " + res.status));
    return data;
  }
  const SUPPORT_WHATSAPP_NUM = "221786800112";
  const SUPPORT_EMAIL = "Bitoxou@gmail.com";

  function sanitizeReportText(raw) {
    return String(raw || "")
      .replace(/MoodleSession\s*=\s*[^\s;&"']+/gi, "MoodleSession=<masque>")
      .replace(/[A-Za-z]:\\Users\\[^\\/\s]+/g, "C:\\Users\\<perso>")
      .replace(/\/(?:Users|home)\/[^/\s]+/g, "/home/<perso>");
  }

  function getActionHumanLabel(overrideLabel) {
    if (overrideLabel) return overrideLabel;
    const labels = {
      courses: "Télécharger des cours",
      videos: "Vidéos de TD",
      both: "Cours + Vidéos",
      watch: "Mode veille",
    };
    return labels[selectedMode] || "unchk-offline";
  }

  function buildErrorReport(detailsList, contextLabel) {
    const promoEl = $("promo-select");
    const filEl = $("filiere-select");
    const promoTxt = promoEl && promoEl.selectedIndex >= 0 ? promoEl.options[promoEl.selectedIndex].textContent : "Non renseignée";
    const detectedFil = connectedInfo && connectedInfo.detected_filiere ? connectedInfo.detected_filiere : "";
    const selectedFil = filEl && filEl.selectedIndex >= 0 ? filEl.options[filEl.selectedIndex].textContent : "Non renseignée";
    const filTxt = detectedFil ? (detectedFil + (selectedFil && !selectedFil.includes(detectedFil) ? (" (sélection : " + selectedFil + ")") : "")) : selectedFil;
    let hostTxt = "Non connecté";
    const rawUrl = (connectedInfo && connectedInfo.base_url) || ($("moodle-url") ? $("moodle-url").value.trim() : "");
    if (rawUrl) {
      try { hostTxt = new URL(rawUrl).host || rawUrl; } catch (_) { hostTxt = rawUrl.slice(0, 60); }
    }
    const osTxt = navigator.platform || "PC";
    const lines = [
      "Salut Bitox, j'ai rencontré un " + ((detailsList && detailsList.length) ? "problème" : "bug") + " sur unchk-offline (v__VERSION__).",
      "",
      "- Promo : " + promoTxt,
      "- Filière : " + filTxt,
      "- Plateforme : " + hostTxt,
      "- Action : " + getActionHumanLabel(contextLabel),
      "- Système : " + osTxt,
    ];
    const errs = (detailsList || []).slice(0, 8);
    if (errs.length) {
      lines.push("", "Détails techniques :");
      for (const e of errs) {
        lines.push("- " + sanitizeReportText(e));
      }
    } else {
      lines.push("", "Description du bug : ");
    }
    let body = lines.join("\n");
    if (body.length > 1500) body = body.slice(0, 1480) + "\n... (tronqué)";
    const subject = "[unchk-offline v__VERSION__] Rapport d'erreur (" + (detectedFil || (filEl ? filEl.value : "UN-CHK")) + ")";
    return { subject, body };
  }

  function appendErrorReportWidget(container, detailsList, contextLabel) {
    if (!container || !detailsList || !detailsList.length) return;
    const wrap = document.createElement("div");
    wrap.className = "report-wrap";

    const trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = "report-trigger";
    trigger.textContent = "Signaler l'erreur à Bitox (WhatsApp / Email)";

    const panel = document.createElement("div");
    panel.className = "report-panel";

    const hint = document.createElement("div");
    hint.className = "report-panel-hint";
    hint.textContent = "Choisis comment envoyer le rapport pré-rempli (filière, plateforme et erreur). Ton cookie et tes dossiers personnels ne sont jamais inclus.";

    const btns = document.createElement("div");
    btns.className = "report-btns";

    const btnWa = document.createElement("button");
    btnWa.type = "button";
    btnWa.className = "report-btn wa";
    btnWa.textContent = "WhatsApp (+221 78 680 01 12)";
    btnWa.addEventListener("click", () => {
      const rep = buildErrorReport(detailsList, contextLabel);
      const url = "https://wa.me/" + SUPPORT_WHATSAPP_NUM + "?text=" + encodeURIComponent(rep.body);
      window.open(url, "_blank", "noopener,noreferrer");
    });

    const btnMail = document.createElement("button");
    btnMail.type = "button";
    btnMail.className = "report-btn mail";
    btnMail.textContent = "Email (" + SUPPORT_EMAIL + ")";
    btnMail.addEventListener("click", () => {
      const rep = buildErrorReport(detailsList, contextLabel);
      const a = document.createElement("a");
      a.href = "mailto:" + SUPPORT_EMAIL + "?subject=" + encodeURIComponent(rep.subject) + "&body=" + encodeURIComponent(rep.body);
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
    });

    const btnGmail = document.createElement("button");
    btnGmail.type = "button";
    btnGmail.className = "report-btn gmail";
    btnGmail.textContent = "Gmail Web";
    btnGmail.addEventListener("click", () => {
      const rep = buildErrorReport(detailsList, contextLabel);
      const url =
        "https://mail.google.com/mail/?view=cm&fs=1&to=" +
        encodeURIComponent(SUPPORT_EMAIL) +
        "&su=" + encodeURIComponent(rep.subject) +
        "&body=" + encodeURIComponent(rep.body);
      window.open(url, "_blank", "noopener,noreferrer");
    });

    const btnCopy = document.createElement("button");
    btnCopy.type = "button";
    btnCopy.className = "report-btn copy";
    btnCopy.textContent = "Copier le rapport";
    btnCopy.addEventListener("click", async () => {
      const rep = buildErrorReport(detailsList, contextLabel);
      let ok = false;
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(rep.body);
          ok = true;
        }
      } catch (_) {}
      if (!ok) {
        try {
          const ta = document.createElement("textarea");
          ta.value = rep.body;
          ta.style.position = "fixed";
          ta.style.opacity = "0";
          document.body.appendChild(ta);
          ta.select();
          ok = document.execCommand("copy");
          document.body.removeChild(ta);
        } catch (_) {}
      }
      btnCopy.textContent = ok ? "Rapport copié !" : "Copie impossible";
      setTimeout(() => { btnCopy.textContent = "Copier le rapport"; }, 2500);
    });

    btns.appendChild(btnWa);
    btns.appendChild(btnMail);
    btns.appendChild(btnGmail);
    btns.appendChild(btnCopy);
    panel.appendChild(hint);
    panel.appendChild(btns);

    trigger.addEventListener("click", () => {
      panel.classList.toggle("open");
    });

    wrap.appendChild(trigger);
    wrap.appendChild(panel);
    container.appendChild(wrap);
  }

  function showBox(id, msg, kind, reportContext) {
    const el = $(id);
    el.textContent = msg || "";
    el.className = "status-box" + (msg ? (" show " + (kind || "ok")) : "");
    if (msg && kind === "err" && reportContext) {
      appendErrorReportWidget(el, [msg], reportContext);
    }
  }

  // ---------- Navigation Wizard ----------
  function goToStep(stepNum) {
    currentStep = stepNum;
    for (let i = 1; i <= 4; i++) {
      const sec = $("step-" + i);
      const pill = $("pill-step-" + i);
      sec.classList.toggle("is-active", i === stepNum);
      pill.classList.remove("active", "done", "clickable");
      if (i === stepNum) {
        pill.classList.add("active");
      } else if (i < stepNum) {
        pill.classList.add("done");
        if (!isBusyTransfer) pill.classList.add("clickable");
      }
    }
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  for (let i = 1; i <= 3; i++) {
    $("pill-step-" + i).addEventListener("click", () => {
      if (isBusyTransfer) return;
      if (i < currentStep) goToStep(i);
    });
  }

  // ---------- Étape 1 : Promo / Filière -> Plateforme + Guides Lightbox ----------
  function resolvePlatformClient(promoId, filiereId) {
    const fil = (INITIAL_CONFIG.filieres || []).find((f) => f.id === filiereId);
    const pole = fil ? fil.pole : "";
    for (const pf of (INITIAL_CONFIG.platforms || [])) {
      const matchPromo = pf.promo === promoId || (Array.isArray(pf.promos) && pf.promos.includes(promoId));
      if (!matchPromo) continue;
      if (pf.filiere && pf.filiere === filiereId) {
        return { found: true, url: pf.url, name: pf.name };
      }
      const matchPole = pole && (pf.pole === pole || (Array.isArray(pf.poles) && pf.poles.includes(pole)));
      if (!pf.filiere && matchPole) {
        return { found: true, url: pf.url, name: pf.name };
      }
    }
    return { found: false, url: "", name: "" };
  }

  function openLightbox(src, alt) {
    $("img-lightbox-pic").src = src;
    $("img-lightbox-pic").alt = alt || "Aperçu du guide";
    $("img-lightbox").classList.add("open");
  }
  $("img-guide-ent").addEventListener("click", () => openLightbox("/assets/guide-ent.png", "Guide ENT"));
  $("img-guide-cookie").addEventListener("click", () => openLightbox("/assets/guide-cookie.png", "Guide MoodleSession"));
  $("img-lightbox").addEventListener("click", () => $("img-lightbox").classList.remove("open"));
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") $("img-lightbox").classList.remove("open");
  });

  function populateSelectors() {
    const pSel = $("promo-select");
    const fSel = $("filiere-select");
    pSel.textContent = "";
    fSel.textContent = "";
    for (const p of (INITIAL_CONFIG.promos || [])) {
      const opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = p.label;
      pSel.appendChild(opt);
    }
    for (const f of (INITIAL_CONFIG.filieres || [])) {
      const opt = document.createElement("option");
      opt.value = f.id;
      opt.textContent = f.label;
      fSel.appendChild(opt);
    }
    if (INITIAL_CONFIG.last_promo) pSel.value = INITIAL_CONFIG.last_promo;
    if (INITIAL_CONFIG.last_filiere) fSel.value = INITIAL_CONFIG.last_filiere;
    updatePlatformUI(false);
    if (INITIAL_CONFIG.last_url && !$("moodle-url").value) {
      $("moodle-url").value = INITIAL_CONFIG.last_url;
    }
  }

  function updatePlatformUI(forceShowUrl) {
    const pId = $("promo-select").value;
    const fId = $("filiere-select").value;
    const resolved = resolvePlatformClient(pId, fId);
    const banner = $("platform-banner");
    const bText = $("platform-banner-text");
    const editBtn = $("btn-edit-url");
    const urlWrap = $("url-field-wrap");
    const urlInput = $("moodle-url");
    const knownUrls = new Set((INITIAL_CONFIG.platforms || []).map((pf) => pf.url));

    if (resolved.found && !forceShowUrl) {
      urlInput.value = resolved.url;
      bText.textContent = "Plateforme détectée : " + resolved.name + " (" + resolved.url + ")";
      banner.className = "platform-banner";
      editBtn.classList.remove("hidden");
      urlWrap.classList.add("hidden");
    } else if (resolved.found && forceShowUrl) {
      bText.textContent = "Adresse personnalisée (détectée : " + resolved.name + ")";
      banner.className = "platform-banner";
      editBtn.classList.add("hidden");
      urlWrap.classList.remove("hidden");
    } else {
      if (knownUrls.has(urlInput.value.trim())) urlInput.value = "";
      bText.textContent = "Plateforme non pré-enregistrée pour ce choix : colle ton lien Moodle une seule fois ci-dessous.";
      banner.className = "platform-banner unknown";
      editBtn.classList.add("hidden");
      urlWrap.classList.remove("hidden");
    }
  }

  $("promo-select").addEventListener("change", () => updatePlatformUI(false));
  $("filiere-select").addEventListener("change", () => updatePlatformUI(false));
  $("btn-edit-url").addEventListener("click", () => {
    updatePlatformUI(true);
    $("moodle-url").focus();
  });
  $("btn-toggle-session").addEventListener("click", () => {
    const inp = $("moodle-session");
    const show = inp.type === "password";
    inp.type = show ? "text" : "password";
    $("btn-toggle-session").textContent = show ? "Masquer" : "Afficher";
  });

  $("btn-connect").addEventListener("click", async () => {
    const url = $("moodle-url").value.trim();
    const session = $("moodle-session").value.trim();
    const promo = $("promo-select").value;
    const filiere = $("filiere-select").value;
    if (!url) {
      updatePlatformUI(true);
      showBox("connect-status", "Indique l'adresse de ta plateforme Moodle.", "err");
      return;
    }
    if (!session) {
      showBox("connect-status", "Colle ton cookie MoodleSession avant de te connecter.", "err");
      return;
    }
    const btn = $("btn-connect");
    btn.disabled = true;
    btn.textContent = "Connexion en cours...";
    showBox("connect-status", "", "");
    try {
      const data = await apiPost("/api/connect", { url, session, promo, filiere });
      connectedInfo = data;
      allCourses = data.courses || [];
      currentIds = new Set(data.current_ids || []);
      activeLevel = "ALL";
      activeSemester = currentIds.size > 0 ? "current" : "ALL";
      $("connected-chip").textContent = (data.site_name || data.base_url) + " (" + allCourses.length + " cours)";

      const filBanner = $("filiere-info-banner");
      if (data.detected_filiere && data.selected_filiere && data.detected_filiere !== data.selected_filiere) {
        filBanner.textContent =
          "Filière détectée sur ton compte : " + data.detected_filiere +
          " (même plateforme que " + data.selected_filiere + "). Ta préférence a été mise à jour automatiquement.";
        filBanner.classList.remove("hidden");
        $("filiere-select").value = data.detected_filiere;
      } else {
        filBanner.classList.add("hidden");
      }

      if (data.paused_job) {
        const pj = data.paused_job;
        const pctTxt = pj.percent > 0 ? (" (" + pj.percent + " %)") : "";
        $("paused-resume-text").textContent =
          "Téléchargement en pause prêt à reprendre : " + (pj.label || "Sauvegarde précédente") + pctTxt + ".";
        $("paused-resume-banner").classList.remove("hidden");
      } else {
        $("paused-resume-banner").classList.add("hidden");
      }

      if (data.github_issue_url) {
        $("github-propose-link").href = data.github_issue_url;
        $("github-propose-banner").classList.remove("hidden");
      } else {
        $("github-propose-banner").classList.add("hidden");
      }
      buildFilterBars(data.levels || [], data.semesters || []);
      renderCourses();
      goToStep(2);
    } catch (err) {
      showBox("connect-status", err.message, "err", "Connexion Moodle");
    } finally {
      btn.disabled = false;
      btn.textContent = "Se connecter";
    }
  });

  // ---------- Étape 2 : Choix du mode + Reprise sauvegardée ----------
  $("btn-back-to-1").addEventListener("click", () => goToStep(1));
  $("btn-resume-saved").addEventListener("click", async () => {
    const btn = $("btn-resume-saved");
    btn.disabled = true;
    btn.textContent = "Reprise...";
    try {
      const res = await apiPost("/api/paused/resume", {});
      if (res.output_dir) $("output-dir").value = res.output_dir;
      $("paused-resume-banner").classList.add("hidden");
      lastLaunchPayload = { endpoint: "/api/paused/resume", body: {} };
      enterDownloadStage();
    } catch (err) {
      showBox("connect-status", err.message, "err", "Reprise d'un téléchargement");
      $("paused-resume-text").textContent = "Impossible de reprendre : " + err.message;
    } finally {
      btn.disabled = false;
      btn.textContent = "Reprendre maintenant";
    }
  });
  $("btn-clear-saved").addEventListener("click", async () => {
    try { await apiPost("/api/paused/clear", {}); } catch (_) {}
    $("paused-resume-banner").classList.add("hidden");
  });

  function openModeStep3(mode) {
    selectedMode = mode;
    closeChapterView();
    closeVideoCourseView();
    for (const m of ["courses", "videos", "both", "watch"]) {
      $("mode-" + m).classList.toggle("active", m === mode);
    }
    const labels = {
      courses: ["Mode : Mes cours", "Choisis tes matières ou ouvre leurs chapitres", "Coche les matières voulues, clique sur Ouvrir les chapitres pour choisir chapitre par chapitre, ou lance Tout télécharger.", "Télécharger la sélection"],
      videos: ["Mode : Mes vidéos de TD", "Choisis une matière pour voir ses enregistrements", "Chaque carte indique s'il y a de nouvelles vidéos disponibles. Clique sur une matière pour ouvrir son tableau.", "Tout télécharger les nouvelles vidéos"],
      both: ["Mode : Cours + Vidéos", "Choisis les matières (+ vidéos) à sauvegarder", "Supports de cours et enregistrements BigBlueButton seront rangés ensemble.", "Télécharger la sélection"],
      watch: ["Mode : Veille vidéo", "Quelles matières surveiller en mode veille ?", "Les nouvelles séances BigBlueButton seront téléchargées automatiquement dans ton dossier.", "Démarrer le mode veille"],
    };
    const [chip, title, sub, cta] = labels[mode];
    $("step3-mode-chip").textContent = chip;
    $("step3-title").textContent = title;
    $("step3-sub").textContent = sub;
    $("btn-launch").textContent = cta;

    $("panel-opts-sync").classList.toggle("hidden", !(mode === "courses" || mode === "both"));
    $("wrap-opt-chat").classList.toggle("hidden", mode !== "both");
    $("video-scan-bar").classList.toggle("hidden", mode !== "videos");
    $("panel-opts-watch").classList.toggle("hidden", mode !== "watch");
    $("btn-launch-all").classList.toggle("hidden", !(mode === "courses" || mode === "both"));
    showBox("step3-status", "", "");
    renderCourses();
    goToStep(3);
    if (mode === "videos") {
      autoScanVisibleVideos(false);
    }
  }

  $("mode-courses").addEventListener("click", () => openModeStep3("courses"));
  $("mode-videos").addEventListener("click", () => openModeStep3("videos"));
  $("mode-both").addEventListener("click", () => openModeStep3("both"));
  $("mode-watch").addEventListener("click", (e) => {
    if (e.target && e.target.closest("#watch-tip-wrap")) return;
    openModeStep3("watch");
  });
  $("mode-watch").addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      openModeStep3("watch");
    }
  });
  $("btn-watch-tip").addEventListener("click", (e) => {
    e.stopPropagation();
    $("watch-tip-wrap").classList.toggle("is-open");
  });
  document.addEventListener("click", (e) => {
    const wrap = $("watch-tip-wrap");
    if (wrap && !wrap.contains(e.target)) wrap.classList.remove("is-open");
  });

  // ---------- Étape 3 : Filtres, Cours, Vidéos & Dossier ----------
  $("btn-back-to-2").addEventListener("click", () => {
    if (openVideoCourse) {
      closeVideoCourseView();
      return;
    }
    if (openChapterCourse) {
      closeChapterView();
      return;
    }
    goToStep(2);
  });

  function onFilterChanged(levels, semesters) {
    buildFilterBars(levels, semesters);
    renderCourses();
    if (selectedMode === "videos" && !openVideoCourse) {
      autoScanVisibleVideos(false);
    }
  }

  function buildFilterBars(levels, semesters) {
    const lBar = $("level-bar");
    const sBar = $("semester-bar");
    lBar.textContent = "";
    sBar.textContent = "";

    if (levels.length > 1) {
      lBar.classList.remove("hidden");
      const allBtn = makeChip("Tous niveaux", activeLevel === "ALL", () => {
        activeLevel = "ALL";
        onFilterChanged(levels, semesters);
      });
      lBar.appendChild(allBtn);
      for (const lv of levels) {
        lBar.appendChild(makeChip(lv, activeLevel === lv, () => {
          activeLevel = lv;
          onFilterChanged(levels, semesters);
        }));
      }
    } else {
      lBar.classList.add("hidden");
    }

    if (semesters.length > 1) {
      sBar.classList.remove("hidden");
      if (currentIds.size > 0) {
        sBar.appendChild(makeChip("Semestre en cours", activeSemester === "current", () => {
          activeSemester = "current";
          onFilterChanged(levels, semesters);
        }));
      }
      for (const sm of semesters) {
        sBar.appendChild(makeChip(sm, activeSemester === sm, () => {
          activeSemester = sm;
          onFilterChanged(levels, semesters);
        }));
      }
      sBar.appendChild(makeChip("Tous les semestres", activeSemester === "ALL", () => {
        activeSemester = "ALL";
        onFilterChanged(levels, semesters);
      }));
    } else {
      sBar.classList.add("hidden");
    }
  }

  function makeChip(label, isActive, onClick) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "sem-btn" + (isActive ? " active" : "");
    b.textContent = label;
    b.addEventListener("click", onClick);
    return b;
  }

  function getFilteredCourses() {
    const q = ($("search-input").value || "").trim().toLowerCase();
    return allCourses.filter((c) => {
      if (activeLevel !== "ALL" && c.level !== activeLevel) return false;
      if (activeSemester === "current" && currentIds.size > 0 && !currentIds.has(c.id)) return false;
      if (activeSemester !== "ALL" && activeSemester !== "current" && c.semester !== activeSemester) return false;
      if (q && !(c.fullname.toLowerCase().includes(q) || c.ue.toLowerCase().includes(q))) return false;
      return true;
    });
  }

  function getSelectedCourseIds() {
    return Array.from(document.querySelectorAll(".course-cb:checked")).map((cb) => Number(cb.value));
  }

  function updateSelectedCount() {
    const n = getSelectedCourseIds().length;
    $("selected-count").textContent = n + " sélectionnée(s)";
    document.querySelectorAll(".course-card").forEach((card) => {
      const cb = card.querySelector(".course-cb");
      if (cb) card.classList.toggle("selected", cb.checked);
    });
  }

  function closeChapterView() {
    openChapterCourse = null;
    $("chapter-panel").classList.add("hidden");
    $("courses-grid-wrap").classList.remove("hidden");
    $("btn-launch-all").classList.toggle("hidden", !(selectedMode === "courses" || selectedMode === "both"));
    if (selectedMode === "courses" || selectedMode === "both") {
      $("btn-launch").textContent = "Télécharger la sélection";
    }
  }

  function renderChapterTiles(sections) {
    const grid = $("chapter-grid");
    grid.textContent = "";
    if (!sections.length) {
      const empty = document.createElement("div");
      empty.className = "hint";
      empty.textContent = "Aucun chapitre téléchargeable détecté dans cette matière.";
      grid.appendChild(empty);
      return;
    }
    for (const s of sections) {
      const tile = document.createElement("label");
      tile.className = "chapter-tile" + (s.already_downloaded ? " is-done" : "") + (s.kind === "assign" ? " is-assign" : "");

      const top = document.createElement("div");
      top.className = "chapter-tile-top";
      const iconBox = document.createElement("span");
      iconBox.className = "chapter-icon-box";
      if (s.kind === "assign") {
        iconBox.textContent = "A+";
      } else if (s.kind === "eval") {
        iconBox.textContent = "EV";
      } else if (s.kind === "general") {
        iconBox.textContent = "0";
      } else {
        iconBox.textContent = String(s.display_num || s.number);
      }
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.className = "chap-cb";
      cb.value = String(s.number);
      cb.checked = !s.already_downloaded;
      cb.addEventListener("change", () => tile.classList.toggle("selected", cb.checked));
      tile.classList.toggle("selected", cb.checked);
      top.appendChild(iconBox);
      top.appendChild(cb);

      const name = document.createElement("div");
      name.className = "chapter-tile-name";
      name.textContent = s.title;

      const foot = document.createElement("div");
      foot.className = "chapter-tile-foot";
      const cnt = document.createElement("span");
      cnt.textContent = s.item_count + " support(s)";
      foot.appendChild(cnt);
      const pill = document.createElement("span");
      pill.className = "disk-pill " + (s.already_downloaded ? "done" : "new");
      pill.textContent = s.already_downloaded ? "Déjà sur PC" : "Nouveau";
      foot.appendChild(pill);

      tile.appendChild(top);
      tile.appendChild(name);
      tile.appendChild(foot);
      grid.appendChild(tile);
    }
  }

  async function openChaptersForCourse(course) {
    $("courses-grid-wrap").classList.add("hidden");
    $("chapter-panel").classList.remove("hidden");
    $("btn-launch-all").classList.add("hidden");
    $("chapter-course-name").textContent = course.fullname;
    $("chapter-course-ue").textContent = course.ue;
    $("chapter-grid").textContent = "";
    showBox("chapter-status", "Chargement des chapitres de " + course.fullname + "...", "ok");
    $("btn-launch").textContent = "Télécharger les chapitres cochés";
    try {
      const data = await apiPost("/api/course/sections", {
        course_id: course.id,
        output_dir: $("output-dir").value.trim(),
      });
      const sections = data.sections || [];
      openChapterCourse = { course, sections };
      showBox("chapter-status", "", "");
      renderChapterTiles(sections);
    } catch (err) {
      showBox("chapter-status", err.message, "err", "Chargement des chapitres");
    }
  }

  $("btn-chap-back").addEventListener("click", closeChapterView);
  $("btn-chap-all").addEventListener("click", () => {
    document.querySelectorAll(".chap-cb").forEach((cb) => {
      cb.checked = true;
      const t = cb.closest(".chapter-tile");
      if (t) t.classList.add("selected");
    });
  });
  $("btn-chap-none").addEventListener("click", () => {
    document.querySelectorAll(".chap-cb").forEach((cb) => {
      cb.checked = false;
      const t = cb.closest(".chapter-tile");
      if (t) t.classList.remove("selected");
    });
  });
  $("btn-chap-dl-all").addEventListener("click", async () => {
    if (!openChapterCourse) return;
    await launchCoursesDownload([openChapterCourse.course.id], null);
  });

  function closeVideoCourseView() {
    openVideoCourse = null;
    $("video-course-panel").classList.add("hidden");
    $("courses-grid-wrap").classList.remove("hidden");
    $("video-scan-bar").classList.toggle("hidden", selectedMode !== "videos");
    if (selectedMode === "videos") {
      updateVideoGlobalCTA();
    }
  }

  function updateVideoGlobalCTA() {
    if (selectedMode !== "videos" || openVideoCourse) return;
    const visIds = new Set(getFilteredCourses().map((c) => c.id));
    let totalNew = 0;
    for (const cid of visIds) {
      const list = videosByCourse.get(cid) || [];
      totalNew += list.filter((r) => !r.already_downloaded).length;
    }
    $("btn-launch").textContent = totalNew > 0
      ? ("Tout télécharger (" + totalNew + " nouvelle(s) vidéo(s))")
      : "Aucune nouvelle vidéo à télécharger";
  }

  async function autoScanVisibleVideos(forceRefresh) {
    const visible = getFilteredCourses();
    if (!visible.length) return;
    const toScan = forceRefresh
      ? visible.map((c) => c.id)
      : visible.filter((c) => !videosScannedIds.has(c.id)).map((c) => c.id);
    if (!toScan.length) {
      updateVideoGlobalCTA();
      return;
    }
    if (videosScanInFlight) return;
    videosScanInFlight = true;
    const btn = $("btn-scan-videos");
    btn.disabled = true;
    btn.textContent = "Analyse...";
    $("video-scan-summary").textContent = "Analyse des salles BigBlueButton sur " + toScan.length + " matière(s)...";
    renderCourses();
    try {
      const data = await apiPost("/api/recordings/scan", {
        course_ids: toScan,
        output_dir: $("output-dir").value.trim(),
      });
      const recs = data.recordings || [];
      for (const cid of toScan) {
        videosByCourse.set(cid, []);
        videosScannedIds.add(cid);
      }
      for (const r of recs) {
        if (!videosByCourse.has(r.course_id)) videosByCourse.set(r.course_id, []);
        videosByCourse.get(r.course_id).push(r);
      }
      scannedRecs = Array.from(videosByCourse.values()).flat();
      let newTot = 0;
      for (const c of visible) {
        newTot += (videosByCourse.get(c.id) || []).filter((r) => !r.already_downloaded).length;
      }
      $("video-scan-summary").textContent = newTot > 0
        ? (newTot + " nouvelle(s) vidéo(s) disponible(s). Clique sur une matière pour ouvrir son tableau.")
        : "Toutes les vidéos détectées sont déjà à jour. Clique sur une matière pour voir ses séances.";
    } catch (err) {
      $("video-scan-summary").textContent = "Analyse incomplète : " + err.message;
    } finally {
      videosScanInFlight = false;
      btn.disabled = false;
      btn.textContent = "Actualiser les vidéos";
      renderCourses();
      updateVideoGlobalCTA();
    }
  }

  async function openVideosForCourse(course) {
    openVideoCourse = course;
    $("courses-grid-wrap").classList.add("hidden");
    $("video-scan-bar").classList.add("hidden");
    $("video-course-panel").classList.remove("hidden");
    $("video-course-name").textContent = course.fullname;
    $("video-course-ue").textContent = course.ue;
    $("btn-launch").textContent = "Télécharger la sélection";
    showBox("step3-status", "", "");

    if (!videosScannedIds.has(course.id)) {
      $("rec-list").classList.add("hidden");
      showBox("scan-status", "Recherche des enregistrements BigBlueButton de " + course.fullname + "...", "ok");
      try {
        const data = await apiPost("/api/recordings/scan", {
          course_ids: [course.id],
          output_dir: $("output-dir").value.trim(),
        });
        const recs = data.recordings || [];
        videosByCourse.set(course.id, recs);
        videosScannedIds.add(course.id);
        scannedRecs = Array.from(videosByCourse.values()).flat();
      } catch (err) {
        showBox("scan-status", err.message, "err", "Scan des vidéos BigBlueButton");
        return;
      }
    }

    const courseRecs = videosByCourse.get(course.id) || [];
    if (!courseRecs.length) {
      $("rec-list").classList.add("hidden");
      $("btn-rec-dl-all-new").classList.add("hidden");
      showBox("scan-status", "Aucun enregistrement BigBlueButton publié pour cette matière.", "ok");
    } else {
      const newN = courseRecs.filter((r) => !r.already_downloaded).length;
      showBox("scan-status", courseRecs.length + " séance(s) au total, dont " + newN + " nouvelle(s).", "ok");
      renderRecordings(courseRecs);
    }
  }

  $("btn-vid-back").addEventListener("click", closeVideoCourseView);

  function renderCourses() {
    const list = $("course-list");
    const prevChecked = new Set(getSelectedCourseIds());
    const hadAny = document.querySelectorAll(".course-cb").length > 0;
    list.textContent = "";
    const filtered = getFilteredCourses();
    const allowChapters = (selectedMode === "courses" || selectedMode === "both");
    const isVideosMode = (selectedMode === "videos");

    for (let idx = 0; idx < filtered.length; idx++) {
      const c = filtered[idx];
      const card = document.createElement("div");
      card.className = "course-card";

      const cover = document.createElement("div");
      cover.className = "course-cover cov-" + ((c.id + idx) % 5);

      const cbWrap = document.createElement("label");
      cbWrap.className = "course-cb-wrap";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.className = "course-cb";
      cb.value = String(c.id);
      cb.checked = hadAny ? prevChecked.has(c.id) : true;
      cb.addEventListener("change", updateSelectedCount);
      cbWrap.addEventListener("click", (e) => e.stopPropagation());
      cbWrap.appendChild(cb);
      cover.appendChild(cbWrap);

      const tag = [c.level, c.semester].filter(Boolean).join(" ");
      if (tag) {
        const badge = document.createElement("span");
        badge.className = "sem-badge";
        badge.textContent = tag;
        cover.appendChild(badge);
      }

      const onOpenCard = () => {
        if (allowChapters) {
          openChaptersForCourse(c);
        } else if (isVideosMode) {
          openVideosForCourse(c);
        } else {
          cb.checked = !cb.checked;
          updateSelectedCount();
        }
      };

      cover.addEventListener("click", onOpenCard);

      const body = document.createElement("div");
      body.className = "course-card-body";

      const title = document.createElement("div");
      title.className = "course-card-title";
      title.textContent = c.fullname;
      title.addEventListener("click", onOpenCard);
      body.appendChild(title);

      const ue = document.createElement("div");
      ue.className = "course-card-ue";
      ue.textContent = c.ue;
      body.appendChild(ue);

      // Ne pas afficher le chemin du dossier cours en mode Vidéos de TD
      if (!isVideosMode && c.local_path) {
        const loc = document.createElement("div");
        loc.className = "local-path-line";
        loc.textContent = c.local_path;
        body.appendChild(loc);
      }

      const foot = document.createElement("div");
      foot.className = "course-card-foot";
      const pill = document.createElement("span");
      if (isVideosMode) {
        if (videosScannedIds.has(c.id)) {
          const recs = videosByCourse.get(c.id) || [];
          const newN = recs.filter((r) => !r.already_downloaded && !(r.partial_mb > 0)).length;
          const pausedN = recs.filter((r) => !r.already_downloaded && r.partial_mb > 0).length;
          if (pausedN > 0) {
            pill.className = "disk-pill paused";
            pill.textContent = pausedN + " en pause" + (newN > 0 ? (" + " + newN + " nouv.") : "");
          } else if (newN > 0) {
            pill.className = "disk-pill done";
            pill.textContent = newN + (newN > 1 ? " nouvelles vidéos" : " nouvelle vidéo");
          } else {
            pill.className = "disk-pill new";
            pill.textContent = "Aucune nouvelle vidéo";
          }
        } else {
          pill.className = "disk-pill new";
          pill.textContent = videosScanInFlight ? "Analyse..." : "Cliquer pour voir";
        }
      } else {
        pill.className = "disk-pill " + (c.local_path ? "done" : "new");
        pill.textContent = c.local_path ? "Déjà sur ton PC" : "Nouveau";
      }
      foot.appendChild(pill);

      if (allowChapters) {
        const chapBtn = document.createElement("button");
        chapBtn.type = "button";
        chapBtn.className = "link-btn";
        chapBtn.textContent = "Ouvrir les chapitres";
        chapBtn.addEventListener("click", () => openChaptersForCourse(c));
        foot.appendChild(chapBtn);
      } else if (isVideosMode) {
        const vidBtn = document.createElement("button");
        vidBtn.type = "button";
        vidBtn.className = "link-btn";
        vidBtn.textContent = "Voir les vidéos";
        vidBtn.addEventListener("click", () => openVideosForCourse(c));
        foot.appendChild(vidBtn);
      }

      body.appendChild(foot);
      card.appendChild(cover);
      card.appendChild(body);
      list.appendChild(card);
    }

    if (!filtered.length) {
      const empty = document.createElement("div");
      empty.style.padding = "1rem";
      empty.className = "hint";
      empty.textContent = "Aucun cours affiché pour ce filtre.";
      list.appendChild(empty);
    }
    updateSelectedCount();
  }

  $("search-input").addEventListener("input", renderCourses);
  $("btn-check-all").addEventListener("click", () => {
    document.querySelectorAll(".course-cb").forEach((cb) => { cb.checked = true; });
    updateSelectedCount();
  });
  $("btn-uncheck-all").addEventListener("click", () => {
    document.querySelectorAll(".course-cb").forEach((cb) => { cb.checked = false; });
    updateSelectedCount();
  });

  // Lancement vidéos sélectionnées (supporte forceRedownload -> renommage automatique (v2), (v3)...)
  async function launchVideosDownload(recKeys, forceRedownload) {
    showBox("step3-status", "", "");
    if (!recKeys || !recKeys.length) {
      showBox("step3-status", "Aucune nouvelle vidéo sélectionnée à télécharger.", "err");
      return;
    }
    const bodyReq = {
      recording_keys: recKeys,
      output_dir: $("output-dir").value.trim(),
      include_chat: $("opt-chat-video").checked,
      force_redownload: Boolean(forceRedownload),
    };
    try {
      lastLaunchPayload = { endpoint: "/api/recordings/download-selected", body: bodyReq };
      await apiPost(lastLaunchPayload.endpoint, lastLaunchPayload.body);
      // Invalide le cache scan pour rafraîchir les badges après téléchargement
      videosScannedIds.clear();
      enterDownloadStage();
    } catch (err) {
      showBox("step3-status", err.message, "err", "Téléchargement vidéos de TD");
    }
  }

  async function launchCoursesDownload(courseIds, sectionNumbers) {
    showBox("step3-status", "", "");
    if (!courseIds || !courseIds.length) {
      showBox("step3-status", "Sélectionne au moins une matière.", "err");
      return;
    }
    const bodyReq = {
      course_ids: courseIds,
      output_dir: $("output-dir").value.trim(),
      inline_images: $("opt-inline-img").checked,
      include_recordings: selectedMode === "both",
      recordings_only: false,
      include_chat: $("opt-chat").checked,
    };
    if (Array.isArray(sectionNumbers) && sectionNumbers.length > 0) {
      bodyReq.section_numbers = sectionNumbers;
    }
    try {
      lastLaunchPayload = { endpoint: "/api/download", body: bodyReq };
      await apiPost(lastLaunchPayload.endpoint, lastLaunchPayload.body);
      enterDownloadStage();
    } catch (err) {
      showBox("step3-status", err.message, "err", "Téléchargement des cours");
    }
  }

  // Tableau des vidéos BBB d'une matière (style Moodle 201109.png, colonnes propres sans wrap)
  function renderRecordings(recs) {
    const wrap = $("rec-list");
    const tbody = $("rec-tbody");
    tbody.textContent = "";
    if (!recs.length) {
      wrap.classList.add("hidden");
      $("btn-rec-dl-all-new").classList.add("hidden");
      return;
    }
    wrap.classList.remove("hidden");
    const newCount = recs.filter((r) => !r.already_downloaded).length;
    $("btn-rec-dl-all-new").classList.toggle("hidden", newCount === 0);
    $("btn-rec-dl-all-new").textContent = "Tout télécharger (" + newCount + " nouvelle(s))";
    $("rec-check-master").checked = newCount > 0;

    for (const r of recs) {
      const tr = document.createElement("tr");
      if (r.already_downloaded) tr.className = "done-disk";

      const tdCb = document.createElement("td");
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.className = "rec-cb";
      cb.value = r.key;
      cb.dataset.courseId = String(r.course_id);
      cb.dataset.already = r.already_downloaded ? "1" : "0";
      cb.checked = !r.already_downloaded;
      tdCb.appendChild(cb);

      const tdStatus = document.createElement("td");
      tdStatus.className = "col-nowrap";
      const b = document.createElement("span");
      if (r.already_downloaded) {
        b.className = "rec-badge disk";
        b.textContent = "Déjà sur ton PC";
      } else if (r.partial_mb && r.partial_mb > 0) {
        b.className = "rec-badge paused";
        b.textContent = "En pause (" + r.partial_mb.toFixed(1) + " Mo)";
      } else {
        b.className = "rec-badge new";
        b.textContent = "Nouvelle";
      }
      tdStatus.appendChild(b);

      const tdTitle = document.createElement("td");
      const tDiv = document.createElement("div");
      tDiv.className = "rec-title-cell";
      tDiv.textContent = r.title;
      if (r.group) {
        const g = document.createElement("span");
        g.className = "rec-grp";
        g.textContent = r.group;
        tDiv.appendChild(g);
      }
      tdTitle.appendChild(tDiv);
      if (r.local_path) {
        const lp = document.createElement("div");
        lp.className = "local-path-line";
        lp.textContent = "Emplacement : " + r.local_path;
        tdTitle.appendChild(lp);
      }

      const tdDate = document.createElement("td");
      tdDate.className = "col-nowrap";
      tdDate.textContent = r.date_iso || "Inconnue";

      const tdDur = document.createElement("td");
      tdDur.className = "col-nowrap";
      tdDur.textContent = r.duration_min ? (r.duration_min + " min") : "-";

      const tdAct = document.createElement("td");
      tdAct.className = "col-nowrap";
      tdAct.style.textAlign = "right";
      const rowBtn = document.createElement("button");
      rowBtn.type = "button";
      if (r.already_downloaded) {
        rowBtn.className = "btn btn-ghost btn-sm";
        rowBtn.textContent = "Retélécharger (v2)";
        rowBtn.title = "Télécharge une nouvelle copie sans écraser l'existante";
        rowBtn.addEventListener("click", () => launchVideosDownload([r.key], true));
      } else if (r.partial_mb && r.partial_mb > 0) {
        rowBtn.className = "btn btn-primary btn-sm";
        rowBtn.textContent = "Reprendre";
        rowBtn.addEventListener("click", () => launchVideosDownload([r.key], false));
      } else {
        rowBtn.className = "btn btn-ghost btn-sm";
        rowBtn.textContent = "Télécharger";
        rowBtn.addEventListener("click", () => launchVideosDownload([r.key], false));
      }
      tdAct.appendChild(rowBtn);

      tr.appendChild(tdCb);
      tr.appendChild(tdStatus);
      tr.appendChild(tdTitle);
      tr.appendChild(tdDate);
      tr.appendChild(tdDur);
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    }
  }

  $("rec-check-master").addEventListener("change", () => {
    const chk = $("rec-check-master").checked;
    document.querySelectorAll(".rec-cb").forEach((cb) => { cb.checked = chk; });
  });
  $("btn-rec-dl-all-new").addEventListener("click", () => {
    const src = openVideoCourse ? (videosByCourse.get(openVideoCourse.id) || []) : scannedRecs;
    const newKeys = src.filter((r) => !r.already_downloaded).map((r) => r.key);
    launchVideosDownload(newKeys, false);
  });
  $("btn-scan-videos").addEventListener("click", () => autoScanVisibleVideos(true));
  $("btn-rec-new").addEventListener("click", () => {
    document.querySelectorAll(".rec-cb").forEach((cb) => { cb.checked = cb.dataset.already !== "1"; });
  });
  $("btn-rec-all").addEventListener("click", () => {
    document.querySelectorAll(".rec-cb").forEach((cb) => { cb.checked = true; });
  });

  // Sélecteur de dossier natif + rafraîchissement des chemins locaux (diskOnly=true évite tout scan réseau bloquant)
  async function refreshCourseLocalPaths(diskOnly) {
    const outDir = $("output-dir").value.trim();
    if (!outDir || !connectedInfo) return;
    videosScannedIds.clear();
    try {
      const res = await apiPost("/api/courses/status", { output_dir: outDir });
      const map = res.local_paths || {};
      for (const c of allCourses) {
        c.local_path = map[String(c.id)] || "";
      }
      renderCourses();
      if (!diskOnly && selectedMode === "videos" && currentStep === 3) {
        if (openVideoCourse) {
          await openVideosForCourse(openVideoCourse);
        } else {
          await autoScanVisibleVideos(true);
        }
      }
    } catch (_) {}
  }

  $("btn-pick-folder").addEventListener("click", async () => {
    const btn = $("btn-pick-folder");
    btn.disabled = true;
    btn.textContent = "Ouverture...";
    try {
      const data = await apiPost("/api/pick-folder", { current_dir: $("output-dir").value.trim() });
      if (data.path) {
        $("output-dir").value = data.path;
        await refreshCourseLocalPaths();
      }
    } catch (err) {
      showBox("step3-status", err.message, "err", "Sélection du dossier");
    } finally {
      btn.disabled = false;
      btn.textContent = "Parcourir...";
    }
  });
  $("output-dir").addEventListener("change", async () => {
    const val = $("output-dir").value.trim();
    if (!val) return;
    try {
      const data = await apiPost("/api/save-output", { output_dir: val });
      if (data.path) {
        $("output-dir").value = data.path;
        await refreshCourseLocalPaths();
      }
    } catch (_) {}
  });

  // Lancement depuis l'Étape 3 -> Étape 4
  $("btn-launch-all").addEventListener("click", async () => {
    const visibleIds = getFilteredCourses().map((c) => c.id);
    await launchCoursesDownload(visibleIds, null);
  });

  $("btn-launch").addEventListener("click", async () => {
    showBox("step3-status", "", "");
    const outDir = $("output-dir").value.trim();

    if (selectedMode === "videos") {
      if (openVideoCourse) {
        const checkedBoxes = Array.from(document.querySelectorAll(".rec-cb:checked"));
        if (!checkedBoxes.length) {
          showBox("step3-status", "Coche au moins une séance dans le tableau.", "err");
          return;
        }
        const recKeys = checkedBoxes.map((cb) => cb.value);
        const hasAlready = checkedBoxes.some((cb) => cb.dataset.already === "1");
        await launchVideosDownload(recKeys, hasAlready);
      } else {
        const visIds = new Set(getSelectedCourseIds());
        const newKeys = [];
        for (const cid of visIds) {
          for (const r of (videosByCourse.get(cid) || [])) {
            if (!r.already_downloaded) newKeys.push(r.key);
          }
        }
        if (!newKeys.length) {
          showBox("step3-status", "Aucune nouvelle vidéo trouvée sur les matières cochées. Clique sur une matière pour voir ou retélécharger une séance.", "err");
          return;
        }
        await launchVideosDownload(newKeys, false);
      }
      return;
    }

    if (openChapterCourse) {
      const secNums = Array.from(document.querySelectorAll(".chap-cb:checked")).map((cb) => Number(cb.value));
      if (!secNums.length) {
        showBox("step3-status", "Coche au moins un chapitre ou clique sur Tout télécharger cette matière.", "err");
        return;
      }
      await launchCoursesDownload([openChapterCourse.course.id], secNums);
      return;
    }

    const courseIds = getSelectedCourseIds();
    if (!courseIds.length) {
      showBox("step3-status", "Sélectionne au moins une matière.", "err");
      return;
    }

    if (selectedMode === "watch") {
      try {
        await apiPost("/api/watch/start", {
          course_ids: courseIds,
          output_dir: outDir,
          interval_min: Number($("watch-interval").value || 25),
          include_chat: $("opt-chat-watch").checked,
        });
        enterWatchStage();
      } catch (err) {
        showBox("step3-status", err.message, "err", "Mode veille");
      }
      return;
    }

    await launchCoursesDownload(courseIds, null);
  });

  // ---------- Étape 4 : Moteur Avatar Fill + Data-Avatar animé + Détails ----------
  $("avatar-img-base").src = INITIAL_CONFIG.avatar_uri || "";
  $("avatar-img-color").src = INITIAL_CONFIG.avatar_uri || "";

  function setAvatarProgress(pct, stateKind) {
    const clamped = Math.max(0, Math.min(100, Number(pct) || 0));
    const stage = $("avatar-fill-stage");
    stage.style.setProperty("--pct", clamped.toFixed(1) + "%");
    stage.style.setProperty("--pct-num", clamped.toFixed(1));
    stage.classList.toggle("is-running", stateKind === "running");
    stage.classList.toggle("is-done", stateKind === "done");
    stage.classList.toggle("is-paused", stateKind === "paused");
    $("pct-label").textContent = Math.round(clamped) + " %";
  }

  /* Rendu mathématique du Data-Portrait TrueColor animé sur Canvas :
   * Dessine la grille 46x24 de l'avatar Bitox en caractères issus des métriques live
   * (% / Mo / Mo/s / cours), colorés pixel par pixel en vraies couleurs RGB de bas en haut. */
  function renderDataAvatarFrame() {
    if (!detailsOpen) return;
    const cv = $("data-avatar-canvas");
    const c2d = cv.getContext("2d");
    const grid = INITIAL_CONFIG.avatar_mask || [];
    const pal = INITIAL_CONFIG.avatar_palette || {};
    const snap = lastStatusSnap || { percent: 0, running: true, done: false, cancelled: false, mb: 0, active_videos: [], active: [] };
    const pct = Math.max(0, Math.min(100, Number(snap.percent) || 0));

    let rawMetrics = pct.toFixed(1) + "%·" + (snap.mb || 0).toFixed(1) + "Mo·";
    if (snap.active_videos && snap.active_videos.length) {
      const v0 = snap.active_videos[0];
      rawMetrics += v0.done_mb + "/" + v0.total_mb + "Mo·" + v0.speed_mbs + "Mo/s·" + v0.filename + "·";
    } else if (snap.active && snap.active.length) {
      rawMetrics += snap.active[0] + "·";
    }
    rawMetrics += "UN-CHK·BITOX·";
    const stream = rawMetrics.replace(/[^A-Za-z0-9%./:+_-]/g, "·") || "UN-CHK·BITOX·";
    const sLen = stream.length;
    const rows = grid.length;
    const cols = rows ? grid[0].length : 0;

    // Mise à l'échelle Retina nette
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const cellW = 7.2;
    const cellH = 10.6;
    const cssW = Math.ceil(cols * cellW + 8);
    const cssH = Math.ceil(rows * cellH + 8);
    if (cv.width !== Math.round(cssW * dpr) || cv.height !== Math.round(cssH * dpr)) {
      cv.width = Math.round(cssW * dpr);
      cv.height = Math.round(cssH * dpr);
      cv.style.width = cssW + "px";
      cv.style.height = cssH + "px";
    }
    c2d.setTransform(dpr, 0, 0, dpr, 0, 0);
    c2d.clearRect(0, 0, cssW, cssH);
    c2d.font = "700 10.5px 'JetBrains Mono', 'Cascadia Code', Consolas, monospace";
    c2d.textBaseline = "top";

    const isRunning = Boolean(snap.running) && !snap.done && !snap.cancelled;
    const fillY = pct >= 99.9 ? -1 : (pct <= 0.1 ? rows + 1 : Math.round(rows * (1 - pct / 100)));

    for (let y = 0; y < rows; y++) {
      const row = grid[y];
      const py = 4 + y * cellH;
      for (let x = 0; x < cols; x++) {
        const key = row[x];
        if (key === ".") continue;
        const hex = pal[key];
        if (!hex) continue;
        const idx = (x + y * 5 + dataTick * 2) % sLen;
        const glyph = stream[idx];
        if (isRunning && y === fillY) {
          c2d.fillStyle = "#38bdf8";
        } else if (y >= fillY) {
          c2d.fillStyle = hex;
        } else {
          c2d.fillStyle = "rgba(100, 116, 139, 0.36)";
        }
        c2d.fillText(glyph, 4 + x * cellW, py);
      }
    }

    // Bulle de dialogue animée (machine à écrire)
    const fullSpeech = snap.cancelled
      ? "Pause propre ! Clique sur Reprendre pour continuer exactement ici."
      : (snap.failed
        ? "Oups, coupure réseau ! Clique sur Reprendre pour continuer exactement ici."
        : (INITIAL_CONFIG.speech_text || "Hey toi silonek ? Hésite pas à me faire tes retours sur bitoxou@gmail.com"));
    if (snap.done || snap.cancelled || snap.failed) {
      $("speech-bubble-text").textContent = fullSpeech;
      $("speech-caret").style.display = "none";
    } else {
      const cycle = fullSpeech.length + 34;
      const pos = Math.min(fullSpeech.length, ((dataTick * 2) % cycle) + 6);
      $("speech-bubble-text").textContent = fullSpeech.slice(0, pos);
      $("speech-caret").style.display = "inline-block";
    }
  }

  function startDataAnim() {
    if (dataAnimTimer) clearInterval(dataAnimTimer);
    dataAnimTimer = setInterval(() => {
      dataTick += 1;
      renderDataAvatarFrame();
    }, 140);
  }
  function stopDataAnim() {
    if (dataAnimTimer) {
      clearInterval(dataAnimTimer);
      dataAnimTimer = null;
    }
  }

  $("btn-toggle-details").addEventListener("click", () => {
    detailsOpen = !detailsOpen;
    $("details-drawer").classList.toggle("open", detailsOpen);
    $("btn-toggle-details").textContent = detailsOpen ? "Masquer les détails" : "Voir les détails";
    if (detailsOpen) {
      renderDataAvatarFrame();
    }
  });

  // ---------- Suivi 3D léger de l'avatar à la souris + bulle wolof périodique (60 s) ----------
  let wolofTimer = null;
  function showWolofBubble() {
    if (!isBusyTransfer) return;
    $("wolof-bubble").classList.remove("hidden");
  }
  function hideWolofBubble(reschedule) {
    $("wolof-bubble").classList.add("hidden");
    if (wolofTimer) {
      clearTimeout(wolofTimer);
      wolofTimer = null;
    }
    if (reschedule && isBusyTransfer) {
      wolofTimer = setTimeout(showWolofBubble, 60000);
    }
  }
  $("btn-wolof-ok").addEventListener("click", () => hideWolofBubble(true));

  /* Suivi 3D CSS de la tête Bitox selon la position du curseur (±12 deg, 0 % charge CPU) */
  const prefersReducedMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (!prefersReducedMotion) {
    document.addEventListener("mousemove", (e) => {
      if (currentStep !== 4) return;
      const stage = $("avatar-fill-stage");
      if (!stage) return;
      const rect = stage.getBoundingClientRect();
      const cx = rect.left + rect.width / 2;
      const cy = rect.top + rect.height / 2;
      const dx = Math.max(-1, Math.min(1, (e.clientX - cx) / 360));
      const dy = Math.max(-1, Math.min(1, (e.clientY - cy) / 300));
      const rotY = (dx * 12).toFixed(2);
      const rotX = (-dy * 10).toFixed(2);
      const tx = (dx * 5).toFixed(1);
      const ty = (dy * 4).toFixed(1);
      stage.style.transform = "rotateX(" + rotX + "deg) rotateY(" + rotY + "deg) translate3d(" + tx + "px, " + ty + "px, 0)";
    });
    document.addEventListener("mouseleave", () => {
      const stage = $("avatar-fill-stage");
      if (stage) stage.style.transform = "rotateX(0deg) rotateY(0deg) translate3d(0, 0, 0)";
    });
  }

  function enterDownloadStage() {
    isBusyTransfer = true;
    detailsOpen = false;
    $("details-drawer").classList.remove("open");
    $("btn-toggle-details").textContent = "Voir les détails";
    $("view-watch").classList.add("hidden");
    $("view-download").classList.remove("hidden");
    $("post-download-actions").classList.remove("show");
    $("btn-cancel-dl").classList.remove("hidden");
    $("btn-cancel-dl").disabled = false;
    $("btn-cancel-dl").textContent = "Mettre en pause";
    $("active-transfers-list").textContent = "";
    $("queue-list").textContent = "";
    $("course-log").textContent = "";
    setAvatarProgress(0, "running");
    $("compact-summary").textContent = "Démarrage du téléchargement...";
    hideWolofBubble(false);
    wolofTimer = setTimeout(showWolofBubble, 10000);
    goToStep(4);
    startDataAnim();
    if (pollTimer) clearInterval(pollTimer);
    pollDownloadStatus();
    pollTimer = setInterval(pollDownloadStatus, 450);
  }

  function formatSpeedText(v) {
    if (v.speed_text) return v.speed_text;
    if (v.speed_mbs > 0) return v.speed_mbs.toFixed(1) + " Mo/s";
    return "";
  }

  function formatUnitCounter(st) {
    const u = st.unit_label || "cours";
    const tot = st.total_items || st.total_courses || 1;
    const done = (u === "cours") ? (st.completed_courses || 0) : (st.completed_items || 0);
    if (u === "vidéos") {
      if (st.running && done < tot) return "Vidéo " + Math.min(tot, done + 1) + "/" + tot;
      return done + "/" + tot + " vidéos";
    }
    if (u === "chapitres") {
      if (st.running && done < tot) return "Chapitre " + Math.min(tot, done + 1) + "/" + tot;
      return done + "/" + tot + " chapitres";
    }
    return (st.completed_courses || 0) + "/" + (st.total_courses || 1) + " cours";
  }

  async function pollDownloadStatus() {
    try {
      const st = await apiGet("/api/status");
      lastStatusSnap = st;
      const stateKind = st.running ? "running" : ((st.cancelled || st.failed) ? "paused" : "done");
      setAvatarProgress(st.percent, stateKind);

      // Résumé compact 1 ligne (affiche l'unité réelle + le débit, y compris en Ko/s)
      const vids = st.active_videos || [];
      const unitTxt = formatUnitCounter(st);
      if (st.running && vids.length) {
        const v0 = vids[0];
        const extra = vids.length > 1 ? (" (+" + (vids.length - 1) + ")") : "";
        const spdTxt = formatSpeedText(v0);
        const spd = spdTxt ? (" | " + spdTxt) : "";
        const totTxt = v0.total_mb > 0 ? (" / " + v0.total_mb.toFixed(1) + " Mo") : " Mo";
        $("compact-summary").textContent =
          unitTxt + " | " +
          v0.done_mb.toFixed(1) + totTxt + spd + " | " + v0.filename + extra;
      } else if (st.running) {
        const cur = (st.active && st.active[0]) ? (" | En cours : " + st.active[0]) : "";
        $("compact-summary").textContent =
          unitTxt + " | " +
          st.downloaded + " fichiers (" + st.mb.toFixed(1) + " Mo)" + cur;
      } else if (st.cancelled) {
        $("compact-summary").textContent =
          "Mis en pause après " + st.elapsed + " s | " + st.downloaded + " fichier(s) enregistrés (" + st.mb.toFixed(1) + " Mo)";
      } else if (st.failed) {
        $("compact-summary").textContent =
          "Interrompu par une erreur réseau après " + st.elapsed + " s | fichiers partiels (.part) conservés";
      } else {
        $("compact-summary").textContent =
          "Terminé en " + st.elapsed + " s | " + st.downloaded + " nouveaux, " +
          st.skipped + " déjà présents (" + st.mb.toFixed(1) + " Mo)";
      }

      // Liste des transferts actifs (dans Détails)
      const actBox = $("active-transfers-list");
      actBox.textContent = "";
      for (const v of vids) {
        const item = document.createElement("div");
        item.className = "transfer-item";
        const top = document.createElement("div");
        top.className = "transfer-item-top";
        const left = document.createElement("span");
        left.textContent = v.filename;
        const right = document.createElement("span");
        const spdTxt = formatSpeedText(v);
        const spd = spdTxt ? (" | " + spdTxt) : "";
        right.textContent = v.done_mb.toFixed(1) + (v.total_mb > 0 ? (" / " + v.total_mb.toFixed(1)) : "") + " Mo" + spd;
        top.appendChild(left);
        top.appendChild(right);
        const bg = document.createElement("div");
        bg.className = "mini-bar-bg";
        const fill = document.createElement("div");
        fill.className = "mini-bar-fill";
        fill.style.width = Math.max(2, Math.min(100, v.percent || 0)) + "%";
        bg.appendChild(fill);
        item.appendChild(top);
        item.appendChild(bg);
        actBox.appendChild(item);
      }

      // File d'attente détaillée (visible quand 2+ vidéos, chapitres ou cours sont en file)
      const qBox = $("queue-list");
      qBox.textContent = "";
      const qItems = st.queue || [];
      if (qItems.length > 1) {
        const qDone = (st.unit_label === "cours") ? (st.completed_courses || 0) : (st.completed_items || 0);
        const qHead = document.createElement("div");
        qHead.className = "queue-head";
        qHead.textContent = "File d'attente (" + qDone + "/" + qItems.length + ")";
        qBox.appendChild(qHead);
        const statusLabels = {
          active: "En cours",
          pending: "En attente",
          done: "Terminé",
          skipped: "Déjà sur PC",
          error: "Erreur",
        };
        for (const qi of qItems) {
          const row = document.createElement("div");
          row.className = "queue-row" + (qi.status === "active" ? " active" : "");
          const nameEl = document.createElement("span");
          nameEl.className = "queue-row-name";
          nameEl.textContent = qi.label || "";
          const badge = document.createElement("span");
          const sKey = statusLabels[qi.status] ? qi.status : "pending";
          badge.className = "queue-badge " + sKey;
          badge.textContent = statusLabels[sKey];
          row.appendChild(nameEl);
          row.appendChild(badge);
          qBox.appendChild(row);
        }
      }

      // Journal des cours terminés et erreurs (dans Détails)
      const logBox = $("course-log");
      logBox.textContent = "";
      for (const f of (st.finished || [])) {
        const row = document.createElement("div");
        row.className = "log-row" + (f.error_count ? " err" : "");
        const left = document.createElement("span");
        left.textContent = f.course;
        const right = document.createElement("span");
        const vTxt = f.videos_downloaded ? (", " + f.videos_downloaded + " vidéo(s)") : "";
        right.textContent = f.downloaded + " nouveaux" + vTxt + ", " + f.skipped + " déjà présents (" + (f.bytes / (1024 * 1024)).toFixed(1) + " Mo)";
        row.appendChild(left);
        row.appendChild(right);
        logBox.appendChild(row);
      }
      for (const fe of (st.friendly_errors || [])) {
        const row = document.createElement("div");
        row.className = "log-row err";
        row.textContent = fe.summary;
        logBox.appendChild(row);
      }

      if (detailsOpen) renderDataAvatarFrame();

      if (st.done && !st.running) {
        isBusyTransfer = false;
        hideWolofBubble(false);
        clearInterval(pollTimer);
        pollTimer = null;
        stopDataAnim();
        renderDataAvatarFrame();
        $("btn-cancel-dl").classList.add("hidden");
        const banner = $("done-banner");
        const techBox = $("error-tech-box");
        techBox.textContent = "";
        const fErrs = st.friendly_errors || [];
        const canResume = Boolean(lastLaunchPayload) && (st.cancelled || fErrs.length > 0);
        $("btn-resume-dl").classList.toggle("hidden", !canResume);

        if (st.cancelled) {
          banner.className = "status-box show err";
          banner.textContent = "Téléchargement mis en pause : tes fichiers partiels (.part) sont conservés pour reprendre exactement ici.";
        } else if (fErrs.length > 0) {
          banner.className = "status-box show err";
          banner.textContent = fErrs[0].summary;
          const det = document.createElement("details");
          det.className = "tech-details";
          const sum = document.createElement("summary");
          sum.textContent = "Voir les détails techniques (" + fErrs.length + ")";
          const pre = document.createElement("pre");
          pre.textContent = fErrs.map((x) => "- " + x.detail).join("\n");
          det.appendChild(sum);
          det.appendChild(pre);
          techBox.appendChild(det);
          appendErrorReportWidget(techBox, fErrs.map((x) => x.detail), "");
        } else {
          banner.className = "status-box show ok";
          banner.textContent = "Terminé ! Dossier enregistré : " + st.output_dir;
        }
        $("post-download-actions").classList.add("show");
        goToStep(4);
      }
    } catch (_) {}
  }

  $("btn-resume-dl").addEventListener("click", async () => {
    if (!lastLaunchPayload) return;
    const btn = $("btn-resume-dl");
    btn.disabled = true;
    try {
      await apiPost(lastLaunchPayload.endpoint, lastLaunchPayload.body);
      enterDownloadStage();
    } catch (err) {
      showBox("done-banner", err.message, "err", "Reprise du téléchargement");
    } finally {
      btn.disabled = false;
    }
  });

  $("btn-cancel-dl").addEventListener("click", async () => {
    const btn = $("btn-cancel-dl");
    btn.disabled = true;
    btn.textContent = "Mise en pause...";
    try {
      await apiPost("/api/download/cancel", {});
    } catch (_) {}
  });

  $("btn-another-action").addEventListener("click", () => {
    closeVideoCourseView();
    closeChapterView();
    goToStep(2);
    refreshCourseLocalPaths(true);
  });
  $("btn-open-folder").addEventListener("click", async () => {
    try { await apiPost("/api/open-folder", {}); } catch (_) {}
  });
  $("btn-post-watch").addEventListener("click", () => {
    openModeStep3("watch");
    refreshCourseLocalPaths(true);
  });

  // ---------- Étape 4 : Mode Veille ----------
  function enterWatchStage() {
    isBusyTransfer = true;
    $("view-download").classList.add("hidden");
    $("view-watch").classList.remove("hidden");
    $("btn-watch-another").classList.add("hidden");
    $("btn-watch-stop").disabled = false;
    goToStep(4);
    if (watchPollTimer) clearInterval(watchPollTimer);
    pollWatchStatus();
    watchPollTimer = setInterval(pollWatchStatus, 1000);
  }

  async function pollWatchStatus() {
    try {
      const w = await apiGet("/api/watch/status");
      const pill = $("watch-state-pill");
      if (w.expired) {
        pill.textContent = "Session expirée";
      } else if (!w.active) {
        pill.textContent = "Veille arrêtée";
      } else if (w.scanning) {
        pill.textContent = "Scan en cours...";
      } else {
        pill.textContent = "Veille active";
      }
      const mm = String(Math.floor((w.seconds_until_next || 0) / 60)).padStart(2, "0");
      const ss = String((w.seconds_until_next || 0) % 60).padStart(2, "0");
      $("watch-countdown").textContent = w.scanning ? "En cours" : (w.active ? (mm + ":" + ss) : "--:--");
      $("watch-total").textContent = String(w.videos_total || 0);
      $("watch-cycle").textContent = String(w.cycle || 0);
      $("watch-sub-line").textContent = "Dossier surveillé : " + (w.output_dir || "");

      const vbox = $("watch-video-box");
      if (w.active_video) {
        vbox.classList.remove("hidden");
        $("watch-video-name").textContent = w.active_video.filename;
        const pct = w.active_video.total_mb > 0 ? Math.min(100, Math.round((w.active_video.done_mb / w.active_video.total_mb) * 100)) : 25;
        const wSpd = formatSpeedText(w.active_video);
        $("watch-video-stats").textContent = w.active_video.done_mb + " / " + w.active_video.total_mb + " Mo" + (wSpd ? (" (" + wSpd + ")") : "");
        $("watch-video-bar").style.width = pct + "%";
      } else {
        vbox.classList.add("hidden");
      }

      const logEl = $("watch-log");
      logEl.textContent = "";
      for (const l of (w.logs || [])) {
        const row = document.createElement("div");
        row.className = "log-row " + (l.kind || "info");
        row.textContent = "[" + l.time + "] " + l.text;
        logEl.appendChild(row);
      }

      if (!w.active) {
        isBusyTransfer = false;
        clearInterval(watchPollTimer);
        watchPollTimer = null;
        $("btn-watch-another").classList.remove("hidden");
        $("btn-watch-stop").disabled = true;
      }
    } catch (_) {}
  }

  $("btn-watch-now").addEventListener("click", async () => {
    try { await apiPost("/api/watch/check-now", {}); } catch (_) {}
  });
  $("btn-watch-stop").addEventListener("click", async () => {
    $("btn-watch-stop").disabled = true;
    try { await apiPost("/api/watch/stop", {}); } catch (_) {}
  });
  $("btn-watch-folder").addEventListener("click", async () => {
    try { await apiPost("/api/open-folder", {}); } catch (_) {}
  });
  $("btn-watch-another").addEventListener("click", () => {
    goToStep(2);
    refreshCourseLocalPaths(true);
  });

  // Fermeture propre (avec popup de confirmation si un téléchargement est actif)
  async function performShutdown() {
    hideWolofBubble(false);
    try { await apiPost("/api/shutdown", {}); } catch (_) {}
    document.body.textContent = "";
    const wrap = document.createElement("div");
    wrap.style.cssText = "min-height:100vh;display:grid;place-items:center;text-align:center;padding:2rem;color:#cbd5e1;";
    wrap.textContent = "Serveur local unchk-offline fermé proprement. Tu peux fermer cet onglet.";
    document.body.appendChild(wrap);
  }

  function requestQuit() {
    if (!isBusyTransfer) {
      performShutdown();
      return;
    }
    let currentLabel = "Un téléchargement";
    if (lastStatusSnap && lastStatusSnap.active_videos && lastStatusSnap.active_videos.length) {
      currentLabel = lastStatusSnap.active_videos[0].filename;
    } else if (lastStatusSnap && lastStatusSnap.active && lastStatusSnap.active.length) {
      currentLabel = lastStatusSnap.active[0];
    }
    $("quit-modal-text").textContent =
      currentLabel + " est actuellement en cours de téléchargement. " +
      "Si tu mets en pause, tes données déjà reçues (.part) restent sauvegardées pour reprendre exactement ici plus tard quand tu relanceras le programme.";
    $("quit-modal").classList.add("open");
  }

  $("btn-quit").addEventListener("click", requestQuit);
  $("btn-post-quit").addEventListener("click", performShutdown);
  $("btn-quit-stay").addEventListener("click", () => $("quit-modal").classList.remove("open"));
  $("btn-quit-force").addEventListener("click", () => {
    $("quit-modal").classList.remove("open");
    performShutdown();
  });
  $("btn-quit-pause").addEventListener("click", async () => {
    const b = $("btn-quit-pause");
    b.disabled = true;
    b.textContent = "Mise en pause...";
    try { await apiPost("/api/download/cancel", {}); } catch (_) {}
    setTimeout(performShutdown, 450);
  });

  // ---------- Modale globale "Signaler un bug" (accessible sur toutes les pages) ----------
  function getCurrentBugPayload() {
    const stepNames = { 1: "Connexion", 2: "Choix de l'action", 3: "Sélection", 4: "Transfert" };
    const ctx = "Étape " + currentStep + " (" + (stepNames[currentStep] || "Accueil") + " / " + getActionHumanLabel("") + ")";
    const recentErrs = (lastStatusSnap && lastStatusSnap.friendly_errors && lastStatusSnap.friendly_errors.length)
      ? lastStatusSnap.friendly_errors.map((x) => x.detail)
      : [];
    return buildErrorReport(recentErrs, ctx);
  }

  $("btn-global-bug").addEventListener("click", () => {
    $("bug-modal").classList.add("open");
  });
  $("btn-bug-close").addEventListener("click", () => $("bug-modal").classList.remove("open"));
  $("bug-modal").addEventListener("click", (e) => {
    if (e.target === $("bug-modal")) $("bug-modal").classList.remove("open");
  });
  $("btn-bug-wa").addEventListener("click", () => {
    const rep = getCurrentBugPayload();
    window.open("https://wa.me/" + SUPPORT_WHATSAPP_NUM + "?text=" + encodeURIComponent(rep.body), "_blank", "noopener,noreferrer");
  });
  $("btn-bug-mail").addEventListener("click", () => {
    const rep = getCurrentBugPayload();
    const a = document.createElement("a");
    a.href = "mailto:" + SUPPORT_EMAIL + "?subject=" + encodeURIComponent(rep.subject) + "&body=" + encodeURIComponent(rep.body);
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
  });
  $("btn-bug-gmail").addEventListener("click", () => {
    const rep = getCurrentBugPayload();
    const url =
      "https://mail.google.com/mail/?view=cm&fs=1&to=" +
      encodeURIComponent(SUPPORT_EMAIL) +
      "&su=" + encodeURIComponent(rep.subject) +
      "&body=" + encodeURIComponent(rep.body);
    window.open(url, "_blank", "noopener,noreferrer");
  });
  $("btn-bug-copy").addEventListener("click", async () => {
    const rep = getCurrentBugPayload();
    const btn = $("btn-bug-copy");
    let ok = false;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(rep.body);
        ok = true;
      }
    } catch (_) {}
    if (!ok) {
      try {
        const ta = document.createElement("textarea");
        ta.value = rep.body;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        ok = document.execCommand("copy");
        document.body.removeChild(ta);
      } catch (_) {}
    }
    btn.textContent = ok ? "Message copié !" : "Copie impossible";
    setTimeout(() => { btn.textContent = "Copier le message"; }, 2500);
  });

  // ---------- Mises à jour GitHub et Annonces Bitox (100 % non bloquant) ----------
  function renderGlobalNotices(info) {
    const box = $("global-notices");
    if (!box) return;
    box.textContent = "";
    if (!info) return;

    if (info.update) {
      const upd = info.update;
      const card = document.createElement("div");
      card.className = "notice-card";
      const head = document.createElement("div");
      head.className = "notice-head";
      const title = document.createElement("div");
      title.className = "notice-title";
      title.textContent = "Nouvelle mise à jour disponible : v" + upd.version;
      const pill = document.createElement("span");
      pill.className = "notice-ver-pill";
      pill.textContent = "Installée : v" + (info.current_version || "__VERSION__");
      head.appendChild(title);
      head.appendChild(pill);
      card.appendChild(head);

      if (upd.notes && upd.notes.length) {
        const ul = document.createElement("ul");
        ul.className = "notice-notes";
        for (const n of upd.notes) {
          const li = document.createElement("li");
          li.textContent = n;
          ul.appendChild(li);
        }
        card.appendChild(ul);
      }

      const acts = document.createElement("div");
      acts.className = "notice-actions";
      const dlBtn = document.createElement("button");
      dlBtn.type = "button";
      dlBtn.className = "btn btn-success btn-sm";
      dlBtn.textContent = "Télécharger la mise à jour";
      dlBtn.addEventListener("click", () => {
        window.open(upd.download_url, "_blank", "noopener,noreferrer");
      });
      const laterBtn = document.createElement("button");
      laterBtn.type = "button";
      laterBtn.className = "btn btn-ghost btn-sm";
      laterBtn.textContent = "Plus tard";
      laterBtn.addEventListener("click", async () => {
        card.remove();
        try { await apiPost("/api/updates/dismiss", { version: upd.version }); } catch (_) {}
      });
      acts.appendChild(dlBtn);
      acts.appendChild(laterBtn);
      card.appendChild(acts);
      box.appendChild(card);
    }

    if (info.announcement) {
      const ann = info.announcement;
      const card = document.createElement("div");
      card.className = "notice-card " + (ann.level === "warning" ? "warning" : "info");
      const head = document.createElement("div");
      head.className = "notice-head";
      const title = document.createElement("div");
      title.className = "notice-title";
      title.textContent = "Message de Bitox : " + (ann.title || "Information");
      head.appendChild(title);
      card.appendChild(head);

      const msg = document.createElement("div");
      msg.className = "notice-msg";
      msg.textContent = ann.message || "";
      card.appendChild(msg);

      const acts = document.createElement("div");
      acts.className = "notice-actions";
      if (ann.link_url) {
        const lkBtn = document.createElement("button");
        lkBtn.type = "button";
        lkBtn.className = "btn btn-primary btn-sm";
        lkBtn.textContent = ann.link_label || "En savoir plus";
        lkBtn.addEventListener("click", () => {
          window.open(ann.link_url, "_blank", "noopener,noreferrer");
        });
        acts.appendChild(lkBtn);
      }
      const okBtn = document.createElement("button");
      okBtn.type = "button";
      okBtn.className = "btn btn-ghost btn-sm";
      okBtn.textContent = "J'ai lu";
      okBtn.addEventListener("click", async () => {
        card.remove();
        try { await apiPost("/api/updates/dismiss", { announcement_id: ann.id }); } catch (_) {}
      });
      acts.appendChild(okBtn);
      card.appendChild(acts);
      box.appendChild(card);
    }
  }

  async function loadUpdatesNotice(attempt) {
    try {
      const data = await apiGet("/api/updates");
      if (data.pending && (attempt || 0) < 3) {
        setTimeout(() => loadUpdatesNotice((attempt || 0) + 1), 1500);
        return;
      }
      if (!data.pending) renderGlobalNotices(data);
    } catch (_) {}
  }

  // Initialisation
  populateSelectors();
  loadUpdatesNotice(0);
})();
</script>
</body>
</html>
"""

NOT_FOUND_HTML = """<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>404 : Page introuvable | unchk-offline</title>
<style>body{background:#070d19;color:#f1f5f9;font-family:"IBM Plex Sans","Segoe UI",sans-serif;display:grid;place-items:center;min-height:100vh;margin:0;text-align:center;}
a{color:#38bdf8;text-decoration:none;font-weight:700;}</style></head>
<body><div><h1 style="font-size:3rem;margin-bottom:0.5rem;">404</h1><p style="color:#94a3b8;margin-bottom:1.2rem;">Cette page n'existe pas sur le serveur local unchk-offline.</p><a href="/">Retour à l'accueil</a></div></body></html>"""


def launch_gui(port: int = 8765, default_output: str = "./Cours_UNCHK"):
    state = AppState(default_output=default_output)
    chosen_port = find_free_port(port)
    allowed_hosts = set()
    allowed_origins = set()

    def _bg_updates():
        info = core.check_updates_and_announcements(timeout=3.5)
        with state.lock:
            state.update_info = info
            state.update_checked = True
    threading.Thread(target=_bg_updates, daemon=True).start()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_security_headers(self, csp: str = None):
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            self.send_header("Cache-Control", "no-store")
            if csp:
                self.send_header("Content-Security-Policy", csp)

        def _check_host(self) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            if host not in allowed_hosts:
                self._send_json(403, {"error": "En-tête Host non autorisé."})
                return False
            return True

        def _check_origin_and_token(self) -> bool:
            if not self._check_host():
                return False
            origin = (self.headers.get("Origin") or "").strip().lower()
            if origin and origin not in allowed_origins:
                self._send_json(403, {"error": "Origine HTTP non autorisée."})
                return False
            sent_token = self.headers.get("X-App-Token") or ""
            if not secrets.compare_digest(sent_token, state.token):
                self._send_json(403, {"error": "Jeton de sécurité local invalide."})
                return False
            return True

        def _send_json(self, code: int, obj: dict):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self._send_security_headers("default-src 'none'")
            self.end_headers()
            self.wfile.write(raw)

        def _send_404(self):
            raw = NOT_FOUND_HTML.encode("utf-8")
            self.send_response(404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self._send_security_headers("default-src 'none'; style-src 'unsafe-inline'")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict:
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len)
            except ValueError as err:
                raise ValueError("Content-Length invalide.") from err
            if length < 0 or length > MAX_BODY_BYTES:
                raise OverflowError("Corps de requête trop volumineux (max 64 Ko).")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("Objet JSON attendu.")
            return parsed

        def do_GET(self):
            if not self._check_host():
                return
            if self.path in ("/", "/index.html"):
                nonce = secrets.token_urlsafe(16)
                local_cfg = core.load_local_config()
                init_cfg_json = (
                    json.dumps(
                        {
                            "promos": core.UN_CHK_PROMOS,
                            "filieres": core.UN_CHK_FILIERES,
                            "platforms": core.get_all_platforms(),
                            "last_promo": local_cfg.get("last_promo", ""),
                            "last_filiere": local_cfg.get("last_filiere", ""),
                            "last_url": local_cfg.get("last_url", ""),
                            "last_output": local_cfg.get("last_output", ""),
                            "avatar_uri": avatar_art.AVATAR_DATA_URI,
                            "avatar_mask": avatar_art.AVATAR_WEB_GRID,
                            "avatar_palette": avatar_art.AVATAR_WEB_PALETTE,
                            "speech_text": avatar_art.SPEECH_BUBBLE_TEXT,
                        },
                        ensure_ascii=False,
                    )
                    .replace("<", "\\u003c")
                    .replace(">", "\\u003e")
                    .replace("&", "\\u0026")
                )
                eff_default_out = local_cfg.get("last_output") or state.default_output
                page = (
                    HTML_TEMPLATE.replace("__VERSION__", core.__version__)
                    .replace("__APP_TOKEN__", state.token)
                    .replace("__CSP_NONCE__", nonce)
                    .replace("__INITIAL_CONFIG__", init_cfg_json)
                    .replace("__DEFAULT_OUTPUT__", html_lib.escape(eff_default_out))
                ).encode("utf-8")
                csp = (
                    f"default-src 'self'; script-src 'nonce-{nonce}'; "
                    "style-src 'unsafe-inline'; img-src 'self' data:; "
                    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self._send_security_headers(csp)
                self.end_headers()
                self.wfile.write(page)
            elif self.path.startswith("/assets/"):
                # Liste blanche stricte des images de guide locales (anti Path Traversal)
                asset_name = self.path[len("/assets/"):]
                allowed_assets = {"guide-ent.png", "guide-cookie.png"}
                if asset_name not in allowed_assets:
                    self._send_404()
                    return
                base_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
                asset_path = base_dir / "docs" / asset_name
                if not asset_path.is_file():
                    self._send_404()
                    return
                data = asset_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self._send_security_headers("default-src 'none'")
                self.end_headers()
                self.wfile.write(data)
            elif self.path == "/api/status":
                if not self._check_origin_and_token():
                    return
                self._send_json(200, state.snapshot())
            elif self.path == "/api/watch/status":
                if not self._check_origin_and_token():
                    return
                self._send_json(200, state.watch_snapshot())
            elif self.path == "/api/updates":
                if not self._check_origin_and_token():
                    return
                with state.lock:
                    if not state.update_checked:
                        payload = {"pending": True}
                    else:
                        payload = dict(state.update_info)
                        payload["pending"] = False
                self._send_json(200, payload)
            else:
                self._send_404()

        def do_POST(self):
            if not self._check_origin_and_token():
                return
            try:
                body = self._read_json()
            except OverflowError as err:
                self._send_json(413, {"error": str(err)})
                return
            except Exception:
                self._send_json(400, {"error": "Requête JSON invalide."})
                return

            if self.path == "/api/connect":
                if not state.allow_connect_attempt():
                    self._send_json(429, {"error": "Trop de tentatives de connexion. Patiente une minute."})
                    return
                url = (body.get("url") or "").strip()
                session = (body.get("session") or "").strip()
                raw_promo = str(body.get("promo") or "").strip().upper()
                raw_filiere = str(body.get("filiere") or "").strip().upper()
                valid_promos = {p["id"] for p in core.UN_CHK_PROMOS}
                valid_filieres = {f["id"] for f in core.UN_CHK_FILIERES}
                promo = raw_promo if raw_promo in valid_promos else ""
                filiere = raw_filiere if raw_filiere in valid_filieres else ""
                try:
                    client = core.MoodleClient(url, session)
                    courses = client.connect_and_list_courses()
                    courses.sort(
                        key=lambda c: (
                            (c.get("coursecategory") or "").lower(),
                            (c.get("fullname") or "").lower(),
                        )
                    )
                    with state.lock:
                        state.client = client
                        state.courses = courses
                    local_cfg_now = core.load_local_config()
                    eff_out = None
                    try:
                        eff_out = core.validate_output_dir(local_cfg_now.get("last_output") or state.default_output)
                    except ValueError:
                        pass
                    clean_list = []
                    for c in courses:
                        loc = core.get_course_local_status(c, eff_out) if eff_out else {"local_path": ""}
                        clean_list.append(
                            {
                                "id": c["id"],
                                "fullname": html_lib.unescape(c.get("fullname") or ""),
                                "ue": html_lib.unescape(c.get("coursecategory") or "Autres Cours"),
                                "level": c.get("_level") or "",
                                "semester": c.get("_semester") or "",
                                "inprogress": bool(c.get("_inprogress")),
                                "local_path": loc["local_path"],
                            }
                        )
                    detected_fil = core.detect_filiere_from_courses(courses)
                    eff_filiere = detected_fil or filiere
                    core.remember_platform(client.base_url, client.site_name, promo=promo, filiere=eff_filiere)
                    current_courses = core.filter_courses_by_semester(courses, "current")
                    paused_saved = local_cfg_now.get("paused_job")
                    if paused_saved and paused_saved.get("base_url") and paused_saved["base_url"].rstrip("/").lower() != client.base_url.rstrip("/").lower():
                        paused_saved = None
                    self._send_json(
                        200,
                        {
                            "base_url": client.base_url,
                            "site_name": client.site_name,
                            "platforms": core.get_all_platforms(),
                            "github_issue_url": core.build_github_platform_issue_url(client.base_url, client.site_name),
                            "courses": clean_list,
                            "levels": core.list_available_levels(courses),
                            "semesters": core.list_available_semesters(courses),
                            "current_ids": [c["id"] for c in current_courses],
                            "detected_filiere": detected_fil,
                            "selected_filiere": filiere,
                            "paused_job": paused_saved,
                        },
                    )
                except Exception as err:
                    self._send_json(400, {"error": str(err)})

            elif self.path == "/api/courses/status":
                with state.lock:
                    if not state.client:
                        self._send_json(400, {"error": "Connecte-toi d'abord à Moodle."})
                        return
                    courses_copy = list(state.courses)
                try:
                    out_root = core.validate_output_dir(body.get("output_dir") or state.default_output)
                except ValueError as err:
                    self._send_json(400, {"error": str(err)})
                    return
                local_paths = {}
                for c in courses_copy:
                    st_loc = core.get_course_local_status(c, out_root)
                    if st_loc["local_path"]:
                        local_paths[str(c["id"])] = st_loc["local_path"]
                self._send_json(200, {"local_paths": local_paths})

            elif self.path == "/api/course/sections":
                with state.lock:
                    if not state.client:
                        self._send_json(400, {"error": "Connecte-toi d'abord à Moodle."})
                        return
                    client = state.client
                    raw_cid = body.get("course_id")
                    target_course = next((c for c in state.courses if c["id"] == raw_cid), None)
                if not target_course:
                    self._send_json(400, {"error": "Matière introuvable dans ta session."})
                    return
                try:
                    out_root = core.validate_output_dir(body.get("output_dir") or state.default_output)
                except ValueError as err:
                    self._send_json(400, {"error": str(err)})
                    return
                try:
                    sections = core.list_course_sections_status(client, target_course, out_root)
                    self._send_json(
                        200,
                        {
                            "course_id": target_course["id"],
                            "course_name": html_lib.unescape(target_course.get("fullname") or ""),
                            "sections": sections,
                        },
                    )
                except core.SessionExpiredError as err:
                    self._send_json(401, {"error": str(err)})
                except Exception as err:
                    self._send_json(400, {"error": core.format_user_error(str(err))["summary"]})

            elif self.path == "/api/pick-folder":
                cur_dir = str(body.get("current_dir") or state.default_output).strip()
                try:
                    chosen_path = pick_folder_in_os(cur_dir)
                except Exception as err:
                    self._send_json(400, {"error": str(err)})
                    return
                if not chosen_path:
                    self._send_json(200, {"cancelled": True})
                    return
                try:
                    validated = str(core.validate_output_dir(chosen_path))
                except ValueError as err:
                    self._send_json(400, {"error": str(err)})
                    return
                core.remember_output_dir(validated)
                with state.lock:
                    state.default_output = validated
                self._send_json(200, {"path": validated})

            elif self.path == "/api/save-output":
                raw_out = str(body.get("output_dir") or "").strip()
                try:
                    validated = str(core.validate_output_dir(raw_out))
                except ValueError as err:
                    self._send_json(400, {"error": str(err)})
                    return
                core.remember_output_dir(validated)
                with state.lock:
                    state.default_output = validated
                self._send_json(200, {"path": validated})

            elif self.path == "/api/download/cancel":
                meta_to_save = None
                with state.lock:
                    if state.running:
                        state._compute_percent_unlocked()
                        state.cancelled = True
                        state.cancel_event.set()
                        if state.current_job_meta:
                            meta_to_save = dict(state.current_job_meta)
                            meta_to_save["percent"] = round(state.last_percent, 1)
                            meta_to_save["saved_at"] = time.strftime("%Y-%m-%d %H:%M")
                if meta_to_save:
                    core.save_paused_job(meta_to_save)
                self._send_json(200, {"ok": True})

            elif self.path == "/api/paused/clear":
                core.clear_paused_job()
                self._send_json(200, {"ok": True})

            elif self.path == "/api/updates/dismiss":
                ver = str(body.get("version") or "").strip()[:24]
                ann_id = str(body.get("announcement_id") or "").strip()[:48]
                core.dismiss_update_notice(version=ver, announcement_id=ann_id)
                with state.lock:
                    if ver and state.update_info.get("update") and state.update_info["update"].get("version") == ver:
                        state.update_info["update"] = None
                    if ann_id and state.update_info.get("announcement") and state.update_info["announcement"].get("id") == ann_id:
                        state.update_info["announcement"] = None
                self._send_json(200, {"ok": True})

            elif self.path == "/api/paused/resume":
                with state.lock:
                    if state.running:
                        self._send_json(409, {"error": "Un téléchargement est déjà en cours."})
                        return
                    if not state.client:
                        self._send_json(400, {"error": "Connecte-toi d'abord à Moodle."})
                        return
                    client = state.client
                    courses_by_id = {c["id"]: c for c in state.courses}
                saved_job = core.load_local_config().get("paused_job")
                if not saved_job:
                    self._send_json(404, {"error": "Aucun téléchargement en pause mémorisé."})
                    return
                try:
                    out_dir = str(core.validate_output_dir(saved_job["output_dir"]))
                except ValueError as err:
                    self._send_json(400, {"error": str(err)})
                    return
                core.remember_output_dir(out_dir)

                if saved_job["kind"] == "download":
                    chosen = [courses_by_id[cid] for cid in saved_job.get("course_ids", []) if cid in courses_by_id]
                    if not chosen:
                        self._send_json(400, {"error": "Les cours de cette reprise ne figurent pas dans ta session."})
                        return
                    allowed_sections = set(saved_job["section_numbers"]) if (saved_job.get("section_numbers") and len(chosen) == 1) else None
                    inline_images = bool(saved_job.get("inline_images", True))
                    include_recordings = bool(saved_job.get("include_recordings", False))
                    include_chat = bool(saved_job.get("include_chat", True))
                    unit_lbl, tot_items, q_items = _build_download_queue(chosen, allowed_sections)
                    state.reset_job(len(chosen), out_dir, unit_label=unit_lbl, total_items=tot_items, queue_items=q_items)
                    with state.lock:
                        state.current_job_meta = dict(saved_job)
                    cancel_event = state.cancel_event

                    def resume_sync_worker():
                        out_root = Path(out_dir)
                        out_root.mkdir(parents=True, exist_ok=True)
                        def on_start(cname):
                            with state.lock: state.active_courses.append(cname)
                            if unit_lbl == "cours":
                                state.set_queue_status(cname, "active")
                        def on_sec_start(cname, sec_num, sec_folder):
                            state.set_queue_status(f"sec:{sec_num}", "active", label=sec_folder)
                        def on_sec_done(cname, sec_num, sec_folder):
                            state.mark_item_done(key=f"sec:{sec_num}", status="done")
                        def on_file(dl_d, sk_d, b_d):
                            with state.lock:
                                state.downloaded += dl_d; state.skipped += sk_d; state.bytes_total += b_d
                        def on_video_prog(cname, fname, done_b, total_b, speed_bps):
                            vpct = round((done_b / total_b) * 100.0, 1) if total_b > 0 else 0.0
                            entry = {
                                "course": cname, "filename": fname, "done_bytes": done_b, "total_bytes": total_b,
                                "done_mb": round(done_b / (1024 * 1024), 1),
                                "total_mb": round(total_b / (1024 * 1024), 1) if total_b > 0 else 0.0,
                                "speed_mbs": round(speed_bps / (1024 * 1024), 2) if speed_bps > 0 else 0.0,
                                "speed_text": core.format_speed(speed_bps),
                                "percent": min(100.0, vpct),
                            }
                            with state.lock:
                                state.active_video = entry
                                state.active_videos[f"{cname}::{fname}"] = entry
                        def on_done(stats):
                            with state.lock:
                                state._compute_percent_unlocked()
                                cname = stats["course"]
                                is_cancelled = bool(stats.get("cancelled"))
                                is_total_fail = bool(stats["errors"]) and stats["downloaded"] == 0 and stats["skipped"] == 0
                                if cname in state.active_courses: state.active_courses.remove(cname)
                                state.active_videos = {k: v for k, v in state.active_videos.items() if v["course"] != cname and core.sanitize_name(v["course"], max_len=60) != cname}
                                if not is_cancelled and not is_total_fail:
                                    state.completed_courses += 1
                                    if unit_lbl == "cours":
                                        state.completed_items = state.completed_courses
                                state.videos_downloaded += stats.get("videos_downloaded", 0)
                                state.finished_courses.append(stats)
                                state.errors.extend(stats["errors"])
                            if unit_lbl == "cours":
                                state.set_queue_status(cname, "error" if is_total_fail else ("pending" if is_cancelled else "done"))
                        try:
                            with concurrent.futures.ThreadPoolExecutor(max_workers=2 if include_recordings else 4) as ex:
                                sec_s_cb = on_sec_start if unit_lbl == "chapitres" else None
                                sec_d_cb = on_sec_done if unit_lbl == "chapitres" else None
                                futs = [ex.submit(core.sync_course, client, c, out_root, inline_images, on_start, on_file, on_done, include_recordings, False, include_chat, on_video_prog, cancel_event, allowed_sections, sec_s_cb, sec_d_cb) for c in chosen]
                                for f in concurrent.futures.as_completed(futs):
                                    try: f.result()
                                    except Exception as err:
                                        with state.lock: state.errors.append(str(err))
                        finally:
                            save_m = None
                            clear_ok = False
                            with state.lock:
                                state._compute_percent_unlocked()
                                state.active_video = None; state.active_videos = {}
                                state.elapsed = time.time() - state.started_at
                                state.running = False; state.done = True
                                if (state.cancelled or state.errors) and state.current_job_meta:
                                    save_m = dict(state.current_job_meta)
                                    save_m["percent"] = round(state.last_percent, 1)
                                    save_m["saved_at"] = time.strftime("%Y-%m-%d %H:%M")
                                elif not state.errors:
                                    clear_ok = True
                            if save_m: core.save_paused_job(save_m)
                            elif clear_ok: core.clear_paused_job()

                    threading.Thread(target=resume_sync_worker, daemon=True).start()
                    self._send_json(200, {"started": len(chosen), "output_dir": out_dir})
                    return

                # kind == "videos" : rescanner les cours concernés si la session a été relancée
                req_keys = list(saved_job.get("recording_keys") or [])
                out_root = Path(out_dir)
                needed_cids = set()
                for k in req_keys:
                    if ":" in k:
                        cid_s = k.split(":", 1)[0]
                        if cid_s.isdigit():
                            needed_cids.add(int(cid_s))
                with state.lock:
                    missing_keys = [k for k in req_keys if k not in state.scanned_recordings]
                if missing_keys:
                    scan_courses = [courses_by_id[cid] for cid in needed_cids if cid in courses_by_id]
                    try:
                        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                            futs = [ex.submit(core.list_course_bbb_recordings, client, c, out_root) for c in scan_courses]
                            for f in concurrent.futures.as_completed(futs):
                                for r in f.result():
                                    with state.lock:
                                        state.scanned_recordings[r["key"]] = r
                    except Exception as err:
                        self._send_json(400, {"error": core.format_user_error(str(err))["summary"]})
                        return

                picked_by_course = {}
                with state.lock:
                    for k in req_keys:
                        rec = state.scanned_recordings.get(k)
                        if rec and rec["course_id"] in courses_by_id:
                            picked_by_course.setdefault(rec["course_id"], []).append(rec)
                if not picked_by_course:
                    core.clear_paused_job()
                    self._send_json(400, {"error": "Impossible de retrouver la séance en pause sur Moodle."})
                    return

                jobs = [(courses_by_id[cid], recs) for cid, recs in picked_by_course.items()]
                all_resume_recs = [r for _, recs in jobs for r in recs]
                q_items = [{"key": str(r["rid"]), "label": _format_rec_queue_label(r), "status": "pending"} for r in all_resume_recs]
                include_chat = bool(saved_job.get("include_chat", True))
                force_redownload = bool(saved_job.get("force_redownload", False))
                state.reset_job(len(jobs), out_dir, unit_label="vidéos", total_items=len(all_resume_recs), queue_items=q_items)
                with state.lock:
                    state.current_job_meta = dict(saved_job)
                cancel_event = state.cancel_event

                def resume_vid_worker():
                    out_root.mkdir(parents=True, exist_ok=True)
                    def on_start(cname):
                        with state.lock: state.active_courses.append(cname)
                    def on_vid_start(cname, rid, rec):
                        state.set_queue_status(str(rid), "active")
                    def on_vid_done(cname, fname, skipped, size_b, rid="", error=""):
                        st_str = "error" if error else ("skipped" if skipped else "done")
                        vkey = f"{cname}::{fname}" if fname else ""
                        state.mark_item_done(key=str(rid), status=st_str, remove_video_key=vkey)
                    def on_file(dl_d, sk_d, b_d):
                        with state.lock:
                            state.downloaded += dl_d; state.skipped += sk_d; state.bytes_total += b_d
                    def on_video_prog(cname, fname, done_b, total_b, speed_bps):
                        vpct = round((done_b / total_b) * 100.0, 1) if total_b > 0 else 0.0
                        entry = {
                            "course": cname, "filename": fname, "done_bytes": done_b, "total_bytes": total_b,
                            "done_mb": round(done_b / (1024 * 1024), 1),
                            "total_mb": round(total_b / (1024 * 1024), 1) if total_b > 0 else 0.0,
                            "speed_mbs": round(speed_bps / (1024 * 1024), 2) if speed_bps > 0 else 0.0,
                            "speed_text": core.format_speed(speed_bps),
                            "percent": min(100.0, vpct),
                        }
                        with state.lock:
                            state.active_video = entry
                            state.active_videos[f"{cname}::{fname}"] = entry
                    def on_done(stats):
                        with state.lock:
                            state._compute_percent_unlocked()
                            cname = stats["course"]
                            is_cancelled = bool(stats.get("cancelled"))
                            is_total_fail = bool(stats["errors"]) and stats["downloaded"] == 0 and stats["skipped"] == 0
                            if cname in state.active_courses: state.active_courses.remove(cname)
                            state.active_videos = {k: v for k, v in state.active_videos.items() if v["course"] != cname and core.sanitize_name(v["course"], max_len=60) != cname}
                            if not is_cancelled and not is_total_fail: state.completed_courses += 1
                            state.videos_downloaded += stats.get("videos_downloaded", 0)
                            state.finished_courses.append(stats)
                            state.errors.extend(stats["errors"])
                    try:
                        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                            futs = [ex.submit(core.download_selected_bbb_recordings, client, c, recs, out_root, include_chat, on_start, on_file, on_done, on_video_prog, cancel_event, force_redownload, on_vid_start, on_vid_done) for c, recs in jobs]
                            for f in concurrent.futures.as_completed(futs):
                                try: f.result()
                                except Exception as err:
                                    with state.lock: state.errors.append(str(err))
                    finally:
                        save_m = None
                        clear_ok = False
                        with state.lock:
                            state._compute_percent_unlocked()
                            state.active_video = None; state.active_videos = {}
                            state.elapsed = time.time() - state.started_at
                            state.running = False; state.done = True
                            if (state.cancelled or state.errors) and state.current_job_meta:
                                save_m = dict(state.current_job_meta)
                                save_m["percent"] = round(state.last_percent, 1)
                                save_m["saved_at"] = time.strftime("%Y-%m-%d %H:%M")
                            elif not state.errors:
                                clear_ok = True
                        if save_m: core.save_paused_job(save_m)
                        elif clear_ok: core.clear_paused_job()

                threading.Thread(target=resume_vid_worker, daemon=True).start()
                self._send_json(200, {"started": len(jobs), "output_dir": out_dir})

            elif self.path == "/api/download":
                with state.lock:
                    if state.running:
                        self._send_json(409, {"error": "Un téléchargement est déjà en cours."})
                        return
                    if not state.client:
                        self._send_json(400, {"error": "Connecte-toi d'abord à Moodle."})
                        return
                    raw_ids = body.get("course_ids")
                    if not isinstance(raw_ids, list):
                        self._send_json(400, {"error": "Liste de cours invalide."})
                        return
                    req_ids = set(raw_ids)
                    chosen = [c for c in state.courses if c["id"] in req_ids]
                    if not chosen:
                        self._send_json(400, {"error": "Aucun cours sélectionné."})
                        return
                    try:
                        out_dir = str(core.validate_output_dir(body.get("output_dir") or state.default_output))
                    except ValueError as err:
                        self._send_json(400, {"error": str(err)})
                        return
                    core.remember_output_dir(out_dir)
                    inline_images = bool(body.get("inline_images", True))
                    include_recordings = bool(body.get("include_recordings", False))
                    recordings_only = bool(body.get("recordings_only", False)) and include_recordings
                    include_chat = bool(body.get("include_chat", True))
                    raw_secs = body.get("section_numbers")
                    allowed_sections = None
                    if isinstance(raw_secs, list) and raw_secs and len(chosen) == 1:
                        allowed_sections = {int(x) for x in raw_secs if isinstance(x, int) or (isinstance(x, str) and x.isdigit())}
                    client = state.client

                unit_lbl, tot_items, q_items = _build_download_queue(chosen, allowed_sections)
                state.reset_job(len(chosen), out_dir, unit_label=unit_lbl, total_items=tot_items, queue_items=q_items)
                job_lbl = html_lib.unescape(chosen[0].get("fullname") or "Cours") if len(chosen) == 1 else f"{len(chosen)} cours"
                with state.lock:
                    state.current_job_meta = {
                        "kind": "download",
                        "label": job_lbl,
                        "base_url": client.base_url,
                        "output_dir": out_dir,
                        "course_ids": [c["id"] for c in chosen],
                        "section_numbers": sorted(allowed_sections) if allowed_sections else [],
                        "include_recordings": include_recordings,
                        "inline_images": inline_images,
                        "include_chat": include_chat,
                    }
                cancel_event = state.cancel_event

                def worker():
                    out_root = Path(out_dir)
                    out_root.mkdir(parents=True, exist_ok=True)

                    def on_start(cname):
                        with state.lock:
                            state.active_courses.append(cname)
                        if unit_lbl == "cours":
                            state.set_queue_status(cname, "active")

                    def on_sec_start(cname, sec_num, sec_folder):
                        state.set_queue_status(f"sec:{sec_num}", "active", label=sec_folder)

                    def on_sec_done(cname, sec_num, sec_folder):
                        state.mark_item_done(key=f"sec:{sec_num}", status="done")

                    def on_file(dl_d, sk_d, b_d):
                        with state.lock:
                            state.downloaded += dl_d
                            state.skipped += sk_d
                            state.bytes_total += b_d

                    def on_video_prog(cname, fname, done_b, total_b, speed_bps):
                        vpct = round((done_b / total_b) * 100.0, 1) if total_b > 0 else 0.0
                        entry = {
                            "course": cname,
                            "filename": fname,
                            "done_bytes": done_b,
                            "total_bytes": total_b,
                            "done_mb": round(done_b / (1024 * 1024), 1),
                            "total_mb": round(total_b / (1024 * 1024), 1) if total_b > 0 else 0.0,
                            "speed_mbs": round(speed_bps / (1024 * 1024), 2) if speed_bps > 0 else 0.0,
                            "speed_text": core.format_speed(speed_bps),
                            "percent": min(100.0, vpct),
                        }
                        with state.lock:
                            state.active_video = entry
                            state.active_videos[f"{cname}::{fname}"] = entry

                    def on_done(stats):
                        with state.lock:
                            state._compute_percent_unlocked()
                            cname = stats["course"]
                            is_cancelled = bool(stats.get("cancelled"))
                            is_total_fail = bool(stats["errors"]) and stats["downloaded"] == 0 and stats["skipped"] == 0
                            if cname in state.active_courses:
                                state.active_courses.remove(cname)
                            state.active_videos = {
                                k: v
                                for k, v in state.active_videos.items()
                                if v["course"] != cname and core.sanitize_name(v["course"], max_len=60) != cname
                            }
                            if not is_cancelled and not is_total_fail:
                                state.completed_courses += 1
                                if unit_lbl == "cours":
                                    state.completed_items = state.completed_courses
                            state.videos_downloaded += stats.get("videos_downloaded", 0)
                            state.finished_courses.append(stats)
                            state.errors.extend(stats["errors"])
                        if unit_lbl == "cours":
                            state.set_queue_status(cname, "error" if is_total_fail else ("pending" if is_cancelled else "done"))

                    max_w = 2 if include_recordings else 4
                    sec_s_cb = on_sec_start if unit_lbl == "chapitres" else None
                    sec_d_cb = on_sec_done if unit_lbl == "chapitres" else None
                    try:
                        with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as ex:
                            futs = [
                                ex.submit(
                                    core.sync_course,
                                    client,
                                    c,
                                    out_root,
                                    inline_images,
                                    on_start,
                                    on_file,
                                    on_done,
                                    include_recordings,
                                    recordings_only,
                                    include_chat,
                                    on_video_prog,
                                    cancel_event,
                                    allowed_sections,
                                    sec_s_cb,
                                    sec_d_cb,
                                )
                                for c in chosen
                            ]
                            for f in concurrent.futures.as_completed(futs):
                                try:
                                    f.result()
                                except Exception as err:
                                    with state.lock:
                                        state.errors.append(str(err))
                    finally:
                        save_m = None
                        clear_ok = False
                        with state.lock:
                            state._compute_percent_unlocked()
                            state.active_video = None
                            state.active_videos = {}
                            state.elapsed = time.time() - state.started_at
                            state.running = False
                            state.done = True
                            if (state.cancelled or state.errors) and state.current_job_meta:
                                save_m = dict(state.current_job_meta)
                                save_m["percent"] = round(state.last_percent, 1)
                                save_m["saved_at"] = time.strftime("%Y-%m-%d %H:%M")
                            elif not state.errors:
                                clear_ok = True
                        if save_m:
                            core.save_paused_job(save_m)
                        elif clear_ok:
                            core.clear_paused_job()

                threading.Thread(target=worker, daemon=True).start()
                self._send_json(200, {"started": len(chosen)})

            elif self.path == "/api/recordings/scan":
                with state.lock:
                    if not state.client:
                        self._send_json(400, {"error": "Connecte-toi d'abord à Moodle."})
                        return
                    raw_ids = body.get("course_ids")
                    if not isinstance(raw_ids, list):
                        self._send_json(400, {"error": "Liste de cours invalide."})
                        return
                    req_ids = set(raw_ids)
                    chosen = [c for c in state.courses if c["id"] in req_ids]
                    if not chosen:
                        self._send_json(400, {"error": "Sélectionne au moins un cours à analyser."})
                        return
                    try:
                        out_root = core.validate_output_dir(body.get("output_dir") or state.default_output)
                    except ValueError as err:
                        self._send_json(400, {"error": str(err)})
                        return
                    client = state.client

                found = []
                try:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                        futs = [ex.submit(core.list_course_bbb_recordings, client, c, out_root) for c in chosen]
                        for f in concurrent.futures.as_completed(futs):
                            found.extend(f.result())
                except core.SessionExpiredError as err:
                    self._send_json(401, {"error": str(err)})
                    return
                except Exception as err:
                    self._send_json(400, {"error": f"Erreur lors du scan vidéo : {err}"})
                    return

                found.sort(key=lambda r: (r["timestamp"], r["course_name"], r["rid"]), reverse=True)
                with state.lock:
                    for r in found:
                        state.scanned_recordings[r["key"]] = r

                minimal = [
                    {
                        "key": r["key"],
                        "course_id": r["course_id"],
                        "course_name": r["course_name"],
                        "ue": r["ue"],
                        "title": r["title"],
                        "group": r["group"],
                        "date_iso": r["date_iso"],
                        "duration_min": r["duration_min"],
                        "already_downloaded": r["already_downloaded"],
                        "local_path": r.get("local_path", ""),
                        "partial_mb": r.get("partial_mb", 0.0),
                    }
                    for r in found
                ]
                self._send_json(200, {"recordings": minimal})

            elif self.path == "/api/recordings/download-selected":
                with state.lock:
                    if state.running:
                        self._send_json(409, {"error": "Un téléchargement est déjà en cours."})
                        return
                    if not state.client:
                        self._send_json(400, {"error": "Connecte-toi d'abord à Moodle."})
                        return
                    raw_keys = body.get("recording_keys")
                    if not isinstance(raw_keys, list) or not raw_keys:
                        self._send_json(400, {"error": "Aucune vidéo sélectionnée."})
                        return
                    picked_by_course = {}
                    courses_by_id = {c["id"]: c for c in state.courses}
                    for k in raw_keys:
                        if not isinstance(k, str):
                            continue
                        rec = state.scanned_recordings.get(k)
                        if not rec:
                            continue
                        cid = rec["course_id"]
                        if cid not in courses_by_id:
                            continue
                        picked_by_course.setdefault(cid, []).append(rec)
                    if not picked_by_course:
                        self._send_json(400, {"error": "Sélection vidéo invalide ou expirée. Relance le scan."})
                        return
                    try:
                        out_dir = str(core.validate_output_dir(body.get("output_dir") or state.default_output))
                    except ValueError as err:
                        self._send_json(400, {"error": str(err)})
                        return
                    core.remember_output_dir(out_dir)
                    include_chat = bool(body.get("include_chat", True))
                    force_redownload = bool(body.get("force_redownload", False))
                    client = state.client
                    jobs = [(courses_by_id[cid], recs) for cid, recs in picked_by_course.items()]

                all_picked_recs = [r for _, recs in jobs for r in recs]
                q_items = [{"key": str(r["rid"]), "label": _format_rec_queue_label(r), "status": "pending"} for r in all_picked_recs]
                state.reset_job(len(jobs), out_dir, unit_label="vidéos", total_items=len(all_picked_recs), queue_items=q_items)
                vid_lbl = all_picked_recs[0]["title"] if len(all_picked_recs) == 1 else f"{len(all_picked_recs)} vidéos de TD"
                with state.lock:
                    state.current_job_meta = {
                        "kind": "videos",
                        "label": vid_lbl,
                        "base_url": client.base_url,
                        "output_dir": out_dir,
                        "course_ids": [c["id"] for c, _ in jobs],
                        "recording_keys": [r["key"] for r in all_picked_recs],
                        "include_chat": include_chat,
                        "force_redownload": force_redownload,
                    }
                cancel_event = state.cancel_event

                def picked_worker():
                    out_root = Path(out_dir)
                    out_root.mkdir(parents=True, exist_ok=True)

                    def on_start(cname):
                        with state.lock:
                            state.active_courses.append(cname)

                    def on_vid_start(cname, rid, rec):
                        state.set_queue_status(str(rid), "active")

                    def on_vid_done(cname, fname, skipped, size_b, rid="", error=""):
                        st_str = "error" if error else ("skipped" if skipped else "done")
                        vkey = f"{cname}::{fname}" if fname else ""
                        state.mark_item_done(key=str(rid), status=st_str, remove_video_key=vkey)

                    def on_file(dl_d, sk_d, b_d):
                        with state.lock:
                            state.downloaded += dl_d
                            state.skipped += sk_d
                            state.bytes_total += b_d

                    def on_video_prog(cname, fname, done_b, total_b, speed_bps):
                        vpct = round((done_b / total_b) * 100.0, 1) if total_b > 0 else 0.0
                        entry = {
                            "course": cname,
                            "filename": fname,
                            "done_bytes": done_b,
                            "total_bytes": total_b,
                            "done_mb": round(done_b / (1024 * 1024), 1),
                            "total_mb": round(total_b / (1024 * 1024), 1) if total_b > 0 else 0.0,
                            "speed_mbs": round(speed_bps / (1024 * 1024), 2) if speed_bps > 0 else 0.0,
                            "speed_text": core.format_speed(speed_bps),
                            "percent": min(100.0, vpct),
                        }
                        with state.lock:
                            state.active_video = entry
                            state.active_videos[f"{cname}::{fname}"] = entry

                    def on_done(stats):
                        with state.lock:
                            state._compute_percent_unlocked()
                            cname = stats["course"]
                            is_cancelled = bool(stats.get("cancelled"))
                            is_total_fail = bool(stats["errors"]) and stats["downloaded"] == 0 and stats["skipped"] == 0
                            if cname in state.active_courses:
                                state.active_courses.remove(cname)
                            state.active_videos = {
                                k: v
                                for k, v in state.active_videos.items()
                                if v["course"] != cname and core.sanitize_name(v["course"], max_len=60) != cname
                            }
                            if not is_cancelled and not is_total_fail:
                                state.completed_courses += 1
                            state.videos_downloaded += stats.get("videos_downloaded", 0)
                            state.finished_courses.append(stats)
                            state.errors.extend(stats["errors"])

                    try:
                        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                            futs = [
                                ex.submit(
                                    core.download_selected_bbb_recordings,
                                    client,
                                    c,
                                    recs,
                                    out_root,
                                    include_chat,
                                    on_start,
                                    on_file,
                                    on_done,
                                    on_video_prog,
                                    cancel_event,
                                    force_redownload,
                                    on_vid_start,
                                    on_vid_done,
                                )
                                for c, recs in jobs
                            ]
                            for f in concurrent.futures.as_completed(futs):
                                try:
                                    f.result()
                                except Exception as err:
                                    with state.lock:
                                        state.errors.append(str(err))
                    finally:
                        save_m = None
                        clear_ok = False
                        with state.lock:
                            state._compute_percent_unlocked()
                            state.active_video = None
                            state.active_videos = {}
                            state.elapsed = time.time() - state.started_at
                            state.running = False
                            state.done = True
                            if (state.cancelled or state.errors) and state.current_job_meta:
                                save_m = dict(state.current_job_meta)
                                save_m["percent"] = round(state.last_percent, 1)
                                save_m["saved_at"] = time.strftime("%Y-%m-%d %H:%M")
                            elif not state.errors:
                                clear_ok = True
                        if save_m:
                            core.save_paused_job(save_m)
                        elif clear_ok:
                            core.clear_paused_job()

                threading.Thread(target=picked_worker, daemon=True).start()
                self._send_json(200, {"started": len(jobs)})

            elif self.path == "/api/watch/start":
                with state.lock:
                    if state.watch_active:
                        self._send_json(409, {"error": "Le mode veille est déjà actif."})
                        return
                    if not state.client:
                        self._send_json(400, {"error": "Connecte-toi d'abord à Moodle."})
                        return
                    raw_ids = body.get("course_ids")
                    if not isinstance(raw_ids, list):
                        self._send_json(400, {"error": "Liste de cours invalide."})
                        return
                    req_ids = set(raw_ids)
                    chosen = [c for c in state.courses if c["id"] in req_ids]
                    if not chosen:
                        self._send_json(400, {"error": "Sélectionne au moins un cours à surveiller."})
                        return
                    try:
                        out_dir = str(core.validate_output_dir(body.get("output_dir") or state.default_output))
                    except ValueError as err:
                        self._send_json(400, {"error": str(err)})
                        return
                    core.remember_output_dir(out_dir)
                    try:
                        raw_interval = int(body.get("interval_min", core.WATCH_DEFAULT_MINUTES))
                    except (TypeError, ValueError):
                        raw_interval = core.WATCH_DEFAULT_MINUTES
                    interval_min = max(core.WATCH_MIN_MINUTES, min(raw_interval, core.WATCH_MAX_MINUTES))
                    include_chat = bool(body.get("include_chat", True))
                    client = state.client

                    state.watch_stop_event = threading.Event()
                    state.watch_wake_event = threading.Event()
                    state.watch_active = True
                    state.watch_scanning = False
                    state.watch_expired = False
                    state.watch_interval_min = interval_min
                    state.watch_course_count = len(chosen)
                    state.watch_cycle = 0
                    state.watch_videos_total = 0
                    state.watch_last_check = ""
                    state.watch_next_check_ts = 0.0
                    state.watch_output_dir = out_dir
                    state.watch_active_video = None
                    state.watch_logs = []

                stop_ev = state.watch_stop_event
                wake_ev = state.watch_wake_event

                def watch_worker():
                    out_root = Path(out_dir)
                    out_root.mkdir(parents=True, exist_ok=True)
                    state.add_watch_log(
                        f"Veille démarrée sur {len(chosen)} cours (scan toutes les {interval_min} min).",
                        "info",
                    )

                    def on_w_video_prog(cname, fname, done_b, total_b, speed_bps):
                        with state.lock:
                            state.watch_active_video = {
                                "course": cname,
                                "filename": fname,
                                "done_mb": round(done_b / (1024 * 1024), 1),
                                "total_mb": round(total_b / (1024 * 1024), 1) if total_b > 0 else 0,
                                "speed_mbs": round(speed_bps / (1024 * 1024), 2) if speed_bps > 0 else 0.0,
                                "speed_text": core.format_speed(speed_bps),
                            }

                    try:
                        while not stop_ev.is_set():
                            wake_ev.clear()
                            with state.lock:
                                state.watch_scanning = True
                                state.watch_cycle += 1
                                cyc = state.watch_cycle
                            try:
                                client.ping_session()
                            except core.SessionExpiredError as err:
                                with state.lock:
                                    state.watch_expired = True
                                    state.watch_scanning = False
                                    state.watch_active = False
                                state.add_watch_log(str(err), "err")
                                return
                            except Exception as err:
                                state.add_watch_log(f"Erreur réseau pendant le ping : {err}", "err")

                            cycle_new = 0
                            for c in chosen:
                                if stop_ev.is_set():
                                    break
                                try:
                                    st = core.sync_course(
                                        client,
                                        c,
                                        out_root,
                                        include_recordings=True,
                                        recordings_only=True,
                                        include_chat=include_chat,
                                        on_video_progress=on_w_video_prog,
                                        cancel_event=stop_ev,
                                    )
                                    if st["videos_downloaded"] > 0:
                                        mb = st["bytes"] / (1024 * 1024)
                                        cycle_new += st["videos_downloaded"]
                                        with state.lock:
                                            state.watch_videos_total += st["videos_downloaded"]
                                        state.add_watch_log(
                                            f"{st['course']} : {st['videos_downloaded']} nouvelle(s) vidéo(s) ({mb:.1f} Mo).",
                                            "ok",
                                        )
                                    for e in st["errors"]:
                                        state.add_watch_log(e, "err")
                                except core.SessionExpiredError as err:
                                    with state.lock:
                                        state.watch_expired = True
                                        state.watch_scanning = False
                                        state.watch_active = False
                                        state.watch_active_video = None
                                    state.add_watch_log(str(err), "err")
                                    return
                                except Exception as err:
                                    state.add_watch_log(f"Erreur sur {c.get('fullname', '')} : {err}", "err")

                            with state.lock:
                                state.watch_active_video = None
                                state.watch_scanning = False
                                state.watch_last_check = time.strftime("%H:%M:%S")
                                state.watch_next_check_ts = time.time() + (interval_min * 60)

                            if cycle_new == 0 and not stop_ev.is_set():
                                state.add_watch_log(f"Passage #{cyc} terminé : aucune nouvelle vidéo.", "info")

                            if stop_ev.is_set():
                                break
                            wake_ev.wait(timeout=interval_min * 60)
                    finally:
                        with state.lock:
                            state.watch_scanning = False
                            state.watch_active_video = None
                            state.watch_active = False
                        if stop_ev.is_set():
                            state.add_watch_log("Mode veille arrêté.", "info")

                threading.Thread(target=watch_worker, daemon=True).start()
                self._send_json(200, {"started": True, "interval_min": interval_min})

            elif self.path == "/api/watch/check-now":
                with state.lock:
                    if not state.watch_active:
                        self._send_json(400, {"error": "Le mode veille n'est pas actif."})
                        return
                    state.watch_wake_event.set()
                self._send_json(200, {"ok": True})

            elif self.path == "/api/watch/stop":
                with state.lock:
                    state.watch_stop_event.set()
                    state.watch_wake_event.set()
                self._send_json(200, {"ok": True})

            elif self.path == "/api/open-folder":
                try:
                    target_dir = state.watch_output_dir if state.watch_active else state.output_dir
                    open_folder_in_os(target_dir)
                    self._send_json(200, {"ok": True})
                except Exception:
                    self._send_json(500, {"error": "Impossible d'ouvrir le dossier local."})

            elif self.path == "/api/shutdown":
                with state.lock:
                    state.cancel_event.set()
                    state.watch_stop_event.set()
                    state.watch_wake_event.set()
                self._send_json(200, {"ok": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()

            else:
                self._send_404()

    server = ThreadingHTTPServer(("127.0.0.1", chosen_port), Handler)
    actual_port = server.server_address[1]
    allowed_hosts.update({f"127.0.0.1:{actual_port}", f"localhost:{actual_port}"})
    allowed_origins.update({f"http://127.0.0.1:{actual_port}", f"http://localhost:{actual_port}"})
    url = f"http://127.0.0.1:{actual_port}"

    core.print_banner(animate=False)
    print(f"  {core.C_GREEN}✔{core.C_RESET} Interface graphique locale démarrée sur : {core.C_BLUE}{core.C_BOLD}{url}{core.C_RESET}")
    print(f"  {core.C_DIM}(100 % local : ferme avec le bouton 'Quitter' dans la page ou Ctrl+C ici){core.C_RESET}\n")

    threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        print(f"  {core.C_ORANGE}Interface fermée.{core.C_RESET}")
