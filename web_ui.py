#!/usr/bin/env python3
"""
Interface graphique web locale pour unchk-offline (100 % stdlib Python, 0 dépendance).
Tourne exclusivement sur 127.0.0.1 avec jeton anti-CSRF généré à chaque lancement.
"""
import concurrent.futures
import html as html_lib
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import unchk_offline as core


MAX_BODY_BYTES = 65536  # 64 Ko max par requête JSON locale
RATE_LIMIT_MAX = 10     # Max 10 tentatives de connexion par fenêtre
RATE_LIMIT_WINDOW = 60  # Fenêtre de 60 secondes


class AppState:
    def __init__(self, default_output: str):
        self.lock = threading.Lock()
        self.token = secrets.token_hex(24)
        self.connect_timestamps = []
        self.client = None
        self.courses = []
        self.default_output = str(core.validate_output_dir(default_output))
        self.running = False
        self.done = False
        self.total_courses = 0
        self.completed_courses = 0
        self.downloaded = 0
        self.skipped = 0
        self.bytes_total = 0
        self.active_courses = []
        self.finished_courses = []
        self.errors = []
        self.output_dir = self.default_output
        self.started_at = 0.0
        self.elapsed = 0.0

    def allow_connect_attempt(self) -> bool:
        now = time.monotonic()
        with self.lock:
            self.connect_timestamps = [t for t in self.connect_timestamps if now - t < RATE_LIMIT_WINDOW]
            if len(self.connect_timestamps) >= RATE_LIMIT_MAX:
                return False
            self.connect_timestamps.append(now)
            return True

    def reset_job(self, total: int, output_dir: str):
        with self.lock:
            self.running = True
            self.done = False
            self.total_courses = total
            self.completed_courses = 0
            self.downloaded = 0
            self.skipped = 0
            self.bytes_total = 0
            self.active_courses = []
            self.finished_courses = []
            self.errors = []
            self.output_dir = output_dir
            self.started_at = time.time()
            self.elapsed = 0.0

    def snapshot(self) -> dict:
        with self.lock:
            elapsed = (time.time() - self.started_at) if self.running else self.elapsed
            pct = int((self.completed_courses / self.total_courses) * 100) if self.total_courses else 0
            minimal_finished = [
                {
                    "course": f["course"],
                    "downloaded": f["downloaded"],
                    "skipped": f["skipped"],
                    "bytes": f["bytes"],
                    "error_count": len(f.get("errors", [])),
                }
                for f in self.finished_courses
            ]
            return {
                "running": self.running,
                "done": self.done,
                "percent": pct,
                "total_courses": self.total_courses,
                "completed_courses": self.completed_courses,
                "downloaded": self.downloaded,
                "skipped": self.skipped,
                "mb": round(self.bytes_total / (1024 * 1024), 2),
                "active": list(self.active_courses),
                "finished": minimal_finished,
                "error_count": len(self.errors),
                "output_dir": self.output_dir,
                "elapsed": round(elapsed, 1),
            }


def open_folder_in_os(path_str: str):
    p = core.validate_output_dir(path_str)
    p.mkdir(parents=True, exist_ok=True)
    if not p.is_dir():
        raise ValueError("Le chemin cible n'est pas un dossier.")
    if sys.platform.startswith("win"):
        os.startfile(str(p))
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(p)])
    else:
        if "microsoft" in os.uname().release.lower():
            try:
                win_p = subprocess.check_output(["wslpath", "-w", str(p)], text=True).strip()
                subprocess.Popen(["explorer.exe", win_p])
                return
            except Exception:
                pass
        subprocess.Popen(["xdg-open", str(p)])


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
    --bg: #060b16;
    --surface: rgba(15, 23, 42, 0.72);
    --surface-strong: rgba(15, 23, 42, 0.9);
    --border: rgba(148, 163, 184, 0.16);
    --text: #f1f5f9;
    --muted: #94a3b8;
    --unchk-blue: #0072bc;
    --unchk-green: #00a651;
    --unchk-orange: #f7941d;
    --danger: #ef4444;
    --radius: 14px;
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
    max-width: 960px;
    margin: 0 auto;
    padding: 2rem 1.25rem 4rem;
  }
  header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 1rem;
    flex-wrap: wrap;
    margin-bottom: 1.75rem;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 0.9rem;
  }
  .logo-badge {
    width: 48px;
    height: 48px;
    border-radius: 14px;
    background: linear-gradient(135deg, var(--unchk-blue), var(--unchk-green) 52%, var(--unchk-orange));
    display: grid;
    place-items: center;
    font-weight: 800;
    font-size: 1.05rem;
    letter-spacing: -0.5px;
    color: #fff;
    box-shadow: 0 8px 28px rgba(0, 114, 188, 0.35);
  }
  h1 {
    font-size: 1.55rem;
    font-weight: 800;
    background: linear-gradient(90deg, #38bdf8, var(--unchk-green) 55%, var(--unchk-orange));
    -webkit-background-clip: text;
    -webkit-text-fill-color: transparent;
  }
  .subtitle { color: var(--muted); font-size: 0.88rem; }
  .pill {
    display: inline-flex;
    align-items: center;
    gap: 0.45rem;
    padding: 0.35rem 0.75rem;
    border-radius: 999px;
    font-size: 0.78rem;
    font-weight: 600;
    background: rgba(0, 166, 81, 0.14);
    border: 1px solid rgba(0, 166, 81, 0.35);
    color: #4ade80;
  }
  .card {
    background: var(--surface);
    backdrop-filter: blur(18px);
    -webkit-backdrop-filter: blur(18px);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 1.5rem;
    margin-bottom: 1.25rem;
    box-shadow: 0 18px 45px rgba(0, 0, 0, 0.35);
    transition: border-color 0.25s ease, transform 0.25s ease;
  }
  .card:hover { border-color: rgba(56, 189, 248, 0.28); }
  .card-title {
    display: flex;
    align-items: center;
    gap: 0.65rem;
    font-size: 1.08rem;
    font-weight: 700;
    margin-bottom: 1rem;
  }
  .step-num {
    width: 26px;
    height: 26px;
    border-radius: 8px;
    display: grid;
    place-items: center;
    font-size: 0.82rem;
    font-weight: 800;
    color: #fff;
  }
  .step-1 { background: var(--unchk-blue); }
  .step-2 { background: var(--unchk-green); }
  .step-3 { background: var(--unchk-orange); }
  .grid-2 {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 1rem;
  }
  @media (max-width: 720px) { .grid-2 { grid-template-columns: 1fr; } }
  label {
    display: block;
    font-size: 0.84rem;
    font-weight: 600;
    color: #cbd5e1;
    margin-bottom: 0.4rem;
  }
  .input-wrap { position: relative; }
  input[type="text"], input[type="password"] {
    width: 100%;
    padding: 0.72rem 0.9rem;
    border-radius: 10px;
    border: 1px solid var(--border);
    background: rgba(2, 6, 23, 0.72);
    color: var(--text);
    font-size: 0.93rem;
    outline: none;
    transition: border-color 0.2s, box-shadow 0.2s;
  }
  input:focus {
    border-color: var(--unchk-blue);
    box-shadow: 0 0 0 3px rgba(0, 114, 188, 0.25);
  }
  .toggle-eye {
    position: absolute;
    right: 10px;
    top: 50%;
    transform: translateY(-50%);
    background: none;
    border: none;
    color: var(--muted);
    cursor: pointer;
    font-size: 0.85rem;
    padding: 4px 6px;
  }
  .hint { font-size: 0.78rem; color: var(--muted); margin-top: 0.35rem; }
  details.help {
    margin-top: 1rem;
    padding: 0.85rem 1rem;
    border-radius: 12px;
    background: rgba(0, 114, 188, 0.08);
    border: 1px solid rgba(0, 114, 188, 0.22);
    font-size: 0.85rem;
  }
  details.help summary { cursor: pointer; font-weight: 600; color: #7dd3fc; }
  details.help ol { margin: 0.65rem 0 0 1.2rem; color: #cbd5e1; }
  details.help li { margin-bottom: 0.3rem; }
  .btn-row { display: flex; gap: 0.75rem; flex-wrap: wrap; align-items: center; margin-top: 1rem; }
  button.btn {
    border: none;
    border-radius: 10px;
    padding: 0.72rem 1.25rem;
    font-weight: 700;
    font-size: 0.9rem;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 0.5rem;
    transition: transform 0.15s ease, filter 0.2s ease, opacity 0.2s ease;
  }
  button.btn:hover:not(:disabled) { transform: translateY(-1px); filter: brightness(1.08); }
  button.btn:disabled { opacity: 0.5; cursor: not-allowed; }
  .btn-primary {
    background: linear-gradient(135deg, var(--unchk-blue), #0284c7);
    color: #fff;
    box-shadow: 0 6px 20px rgba(0, 114, 188, 0.35);
  }
  .btn-success {
    background: linear-gradient(135deg, var(--unchk-green), #059669);
    color: #fff;
    box-shadow: 0 6px 20px rgba(0, 166, 81, 0.35);
  }
  .btn-orange {
    background: linear-gradient(135deg, var(--unchk-orange), #ea580c);
    color: #fff;
  }
  .btn-ghost {
    background: rgba(148, 163, 184, 0.12);
    color: var(--text);
    border: 1px solid var(--border);
  }
  .alert {
    margin-top: 0.85rem;
    padding: 0.75rem 1rem;
    border-radius: 10px;
    font-size: 0.86rem;
    display: none;
  }
  .alert.error { display: block; background: rgba(239, 68, 68, 0.14); border: 1px solid rgba(239, 68, 68, 0.35); color: #fca5a5; }
  .alert.ok { display: block; background: rgba(0, 166, 81, 0.14); border: 1px solid rgba(0, 166, 81, 0.35); color: #86efac; }
  .hidden { display: none !important; }
  .toolbar {
    display: flex;
    gap: 0.65rem;
    flex-wrap: wrap;
    align-items: center;
    margin-bottom: 1rem;
  }
  .toolbar input { flex: 1; min-width: 210px; }
  .ue-group {
    border: 1px solid var(--border);
    border-radius: 12px;
    margin-bottom: 0.75rem;
    overflow: hidden;
    background: rgba(2, 6, 23, 0.45);
  }
  .ue-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 0.65rem 0.9rem;
    background: rgba(0, 114, 188, 0.12);
    border-bottom: 1px solid var(--border);
    font-weight: 700;
    font-size: 0.88rem;
    color: #7dd3fc;
    cursor: pointer;
  }
  .course-item {
    display: flex;
    align-items: center;
    gap: 0.65rem;
    padding: 0.55rem 0.95rem;
    border-bottom: 1px solid rgba(148, 163, 184, 0.08);
    font-size: 0.89rem;
    cursor: pointer;
    transition: background 0.15s;
  }
  .course-item:last-child { border-bottom: none; }
  .course-item:hover { background: rgba(255, 255, 255, 0.04); }
  input[type="checkbox"] { accent-color: var(--unchk-green); width: 16px; height: 16px; cursor: pointer; }
  .progress-track {
    width: 100%;
    height: 14px;
    border-radius: 999px;
    background: rgba(148, 163, 184, 0.14);
    overflow: hidden;
    margin: 0.75rem 0 1rem;
  }
  .progress-fill {
    height: 100%;
    width: 0%;
    border-radius: 999px;
    background: linear-gradient(90deg, var(--unchk-blue), var(--unchk-green) 55%, var(--unchk-orange));
    background-size: 200% 100%;
    animation: shimmer 2.2s linear infinite;
    transition: width 0.35s cubic-bezier(0.22, 1, 0.36, 1);
  }
  @keyframes shimmer { 0% { background-position: 0% 50%; } 100% { background-position: 200% 50%; } }
  .stats-grid {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 0.75rem;
    margin-bottom: 1rem;
  }
  @media (max-width: 640px) { .stats-grid { grid-template-columns: repeat(2, 1fr); } }
  .stat-box {
    background: rgba(2, 6, 23, 0.55);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 0.75rem;
    text-align: center;
  }
  .stat-val { font-size: 1.25rem; font-weight: 800; color: #fff; }
  .stat-lbl { font-size: 0.75rem; color: var(--muted); }
  .log-list {
    max-height: 260px;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 0.4rem;
    font-size: 0.85rem;
  }
  .log-row {
    display: flex;
    justify-content: space-between;
    gap: 0.75rem;
    padding: 0.5rem 0.75rem;
    border-radius: 8px;
    background: rgba(0, 166, 81, 0.08);
    border: 1px solid rgba(0, 166, 81, 0.2);
  }
  .log-row.active {
    background: rgba(247, 148, 29, 0.09);
    border-color: rgba(247, 148, 29, 0.28);
  }
  footer {
    text-align: center;
    color: var(--muted);
    font-size: 0.8rem;
    margin-top: 2rem;
  }
  .spinner {
    width: 15px; height: 15px;
    border: 2px solid rgba(255,255,255,0.3);
    border-top-color: #fff;
    border-radius: 50%;
    animation: spin 0.7s linear infinite;
    display: inline-block;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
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
        <div class="subtitle">Sauvegarde &amp; rangement hors-ligne Moodle UN-CHK • v__VERSION__</div>
      </div>
    </div>
    <div style="display:flex; gap:0.6rem; align-items:center;">
      <span class="pill">
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" aria-hidden="true"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>
        100 % Local (127.0.0.1)
      </span>
      <button class="btn btn-ghost" id="btn-quit" type="button" title="Fermer le serveur local">Quitter</button>
    </div>
  </header>

  <!-- ÉTAPE 1 : CONNEXION -->
  <section class="card" id="step-connect">
    <div class="card-title"><span class="step-num step-1">1</span> Connexion à ta plateforme Moodle UN-CHK</div>
    <div class="grid-2">
      <div>
        <label for="moodle-url">Adresse de ta plateforme de formation</label>
        <input id="moodle-url" type="text" placeholder="https://istne0fgp135.unchk.sn" autocomplete="off" />
        <div class="hint">Celle qui s'ouvre depuis l'ENT -> Formation -> Plateformes de formation (pas <code>ent.unchk.sn</code>).</div>
      </div>
      <div>
        <label for="moodle-session">Cookie temporaire <code>MoodleSession</code></label>
        <div class="input-wrap">
          <input id="moodle-session" type="password" placeholder="Colle la valeur du cookie MoodleSession" autocomplete="off" />
          <button class="toggle-eye" id="btn-toggle-eye" type="button" aria-label="Afficher ou masquer le cookie">Voir</button>
        </div>
        <div class="hint">Jamais enregistré sur disque. Expire dès que tu te déconnectes de Moodle.</div>
      </div>
    </div>

    <details class="help">
      <summary>Comment trouver mon URL et mon cookie MoodleSession en 15 secondes ?</summary>
      <ol>
        <li>Connecte-toi à <b>ent.unchk.sn</b> -> menu de gauche <b>Formation</b> -> <b>Plateformes de formation</b>.</li>
        <li>Clique sur le <b>lien en vert</b> de ta filière/promo (ex. <i>LSIMAC - L1 - Promo 13</i>, IDA, MAI, MIC...).</li>
        <li>Copie l'adresse dans la barre du haut (ex. <code>https://xxxxx.unchk.sn</code>) et colle-la ci-dessus.</li>
        <li>Sur cette page Moodle, fais <b>clic droit n'importe où sur la page -> Inspecter</b> <i>(ou appuie sur <b>F12</b> / <b>Fn+F12</b> / <b>Ctrl+Shift+I</b> si F12 ne marche pas sur ton PC)</i>.</li>
        <li>Dans le panneau qui s'ouvre : onglet <b>Application</b> (Chrome/Brave/Edge) ou <b>Stockage</b> (Firefox) -> <b>Cookies</b> -> clique sur ton site <code>https://...unchk.sn</code>.</li>
        <li>Double-clique sur la valeur de <b>MoodleSession</b>, copie (<code>Ctrl+C</code>) et colle-la ci-dessus.</li>
      </ol>
    </details>

    <div class="btn-row">
      <button class="btn btn-primary" id="btn-connect" type="button">Récupérer mes cours</button>
    </div>
    <div id="connect-msg" class="alert"></div>
  </section>

  <!-- ÉTAPE 2 : SÉLECTION DES COURS -->
  <section class="card hidden" id="step-select">
    <div class="card-title"><span class="step-num step-2">2</span> Choisis les cours à télécharger</div>
    <div class="toolbar">
      <input id="search-input" type="text" placeholder="Filtrer par UE, semestre ou matière (ex: 2, Cybersécurité, Algèbre...)" />
      <button class="btn btn-ghost" id="btn-select-all" type="button">Tout cocher</button>
      <button class="btn btn-ghost" id="btn-select-none" type="button">Tout décocher</button>
    </div>

    <div id="courses-container" style="max-height:360px; overflow-y:auto; padding-right:4px;"></div>

    <div class="grid-2" style="margin-top:1.1rem;">
      <div>
        <label for="output-dir">Dossier de destination</label>
        <input id="output-dir" type="text" value="__DEFAULT_OUTPUT__" />
      </div>
      <div style="display:flex; flex-direction:column; justify-content:center; gap:0.45rem; padding-top:0.6rem;">
        <label style="display:flex; align-items:center; gap:0.5rem; margin:0; cursor:pointer;">
          <input type="checkbox" id="inline-images" checked />
          Intégrer les images dans les livres <code>.html</code> (100 % hors-ligne)
        </label>
        <div class="hint" style="margin:0;">Les fichiers déjà téléchargés seront ignorés automatiquement.</div>
      </div>
    </div>

    <div class="btn-row">
      <button class="btn btn-success" id="btn-download" type="button">Télécharger la sélection (<span id="selected-count">0</span>)</button>
    </div>
    <div id="select-msg" class="alert"></div>
  </section>

  <!-- ÉTAPE 3 : PROGRESSION -->
  <section class="card hidden" id="step-progress">
    <div class="card-title"><span class="step-num step-3">3</span> Téléchargement &amp; rangement en cours</div>
    <div class="progress-track"><div class="progress-fill" id="progress-fill"></div></div>
    <div class="stats-grid">
      <div class="stat-box"><div class="stat-val" id="st-courses">0/0</div><div class="stat-lbl">Cours traités</div></div>
      <div class="stat-box"><div class="stat-val" id="st-new" style="color:#4ade80;">0</div><div class="stat-lbl">Nouveaux fichiers</div></div>
      <div class="stat-box"><div class="stat-val" id="st-skip" style="color:#7dd3fc;">0</div><div class="stat-lbl">Déjà à jour</div></div>
      <div class="stat-box"><div class="stat-val" id="st-mb" style="color:#fbbf24;">0 Mo</div><div class="stat-lbl">Volume téléchargé</div></div>
    </div>
    <div class="log-list" id="log-list"></div>
    <div class="btn-row hidden" id="done-actions">
      <button class="btn btn-orange" id="btn-open-folder" type="button">Ouvrir le dossier des cours</button>
      <button class="btn btn-ghost" id="btn-back-select" type="button">Télécharger d'autres cours</button>
    </div>
    <div id="progress-msg" class="alert"></div>
  </section>

  <footer>
    <b>unchk-offline</b> par
    <a href="https://tarikshiba.github.io/" target="_blank" rel="noopener" style="color:#38bdf8; text-decoration:none; font-weight:600;">Tarikshiba (Portfolio)</a>
    •
    <a href="https://github.com/Tarikshiba/unchk-offline" target="_blank" rel="noopener" style="color:#4ade80; text-decoration:none; font-weight:600;">GitHub</a>
    • Licence MIT • Pense à te déconnecter/reconnecter sur Moodle après utilisation.
  </footer>
</div>

<script nonce="__CSP_NONCE__">
const APP_TOKEN = "__APP_TOKEN__";
let allCourses = [];
let selectedIds = new Set();
let pollTimer = null;

// =========================================================================
// Animation de fond (Canvas 2D) : particules flottantes aux couleurs UN-CHK
// Calcul vectoriel léger (36 nœuds + lignes de proximité) : 100 % hors-ligne
// =========================================================================
(function initAmbientCanvas() {
  const canvas = document.getElementById("bg-canvas");
  const ctx = canvas.getContext("2d");
  const palette = ["#0072bc", "#00a651", "#f7941d"];
  let w = 0, h = 0;
  const nodes = [];

  function resize() {
    w = canvas.width = window.innerWidth;
    h = canvas.height = window.innerHeight;
  }
  window.addEventListener("resize", resize);
  resize();

  for (let i = 0; i < 36; i++) {
    nodes.push({
      x: Math.random() * w,
      y: Math.random() * h,
      vx: (Math.random() - 0.5) * 0.35,
      vy: (Math.random() - 0.5) * 0.35,
      r: 1.6 + Math.random() * 2.2,
      color: palette[i % palette.length],
    });
  }

  function frame() {
    ctx.clearRect(0, 0, w, h);
    const grad = ctx.createRadialGradient(w * 0.2, h * 0.1, 10, w * 0.2, h * 0.1, Math.max(w, h) * 0.6);
    grad.addColorStop(0, "rgba(0, 114, 188, 0.14)");
    grad.addColorStop(0.5, "rgba(0, 166, 81, 0.05)");
    grad.addColorStop(1, "rgba(6, 11, 22, 0)");
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, w, h);

    for (let i = 0; i < nodes.length; i++) {
      const n = nodes[i];
      n.x += n.vx; n.y += n.vy;
      if (n.x < 0 || n.x > w) n.vx *= -1;
      if (n.y < 0 || n.y > h) n.vy *= -1;

      ctx.beginPath();
      ctx.arc(n.x, n.y, n.r, 0, Math.PI * 2);
      ctx.fillStyle = n.color;
      ctx.globalAlpha = 0.55;
      ctx.fill();

      for (let j = i + 1; j < nodes.length; j++) {
        const m = nodes[j];
        const dx = n.x - m.x, dy = n.y - m.y;
        const dist = Math.hypot(dx, dy);
        if (dist < 150) {
          ctx.beginPath();
          ctx.moveTo(n.x, n.y);
          ctx.lineTo(m.x, m.y);
          ctx.strokeStyle = n.color;
          ctx.globalAlpha = (1 - dist / 150) * 0.16;
          ctx.lineWidth = 1;
          ctx.stroke();
        }
      }
    }
    ctx.globalAlpha = 1;
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);
})();

async function api(path, payload = null) {
  const opts = {
    method: payload ? "POST" : "GET",
    headers: { "X-App-Token": APP_TOKEN },
  };
  if (payload) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(payload);
  }
  const res = await fetch(path, opts);
  const data = await res.json();
  if (!res.ok || data.error) throw new Error(data.error || "Erreur serveur local");
  return data;
}

function toggleSession() {
  const inp = document.getElementById("moodle-session");
  const btn = document.getElementById("btn-toggle-eye");
  const show = inp.type === "password";
  inp.type = show ? "text" : "password";
  btn.textContent = show ? "Masquer" : "Voir";
}

function setMsg(id, text, type = "") {
  const el = document.getElementById(id);
  el.textContent = text;
  el.className = "alert" + (type ? " " + type : "");
}

async function connectMoodle() {
  const url = document.getElementById("moodle-url").value.trim();
  const session = document.getElementById("moodle-session").value.trim();
  if (!url || !session) {
    setMsg("connect-msg", "Merci de remplir l'URL Moodle et le cookie MoodleSession.", "error");
    return;
  }
  const btn = document.getElementById("btn-connect");
  btn.disabled = true;
  btn.textContent = "Connexion à Moodle...";
  setMsg("connect-msg", "");
  try {
    const data = await api("/api/connect", { url, session });
    allCourses = data.courses;
    selectedIds = new Set(allCourses.map(c => c.id));
    setMsg("connect-msg", `Connecté ! ${allCourses.length} cours trouvés sur ${data.base_url}.`, "ok");
    document.getElementById("step-select").classList.remove("hidden");
    renderCourses();
    document.getElementById("step-select").scrollIntoView({ behavior: "smooth" });
  } catch (e) {
    setMsg("connect-msg", e.message, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = "Récupérer mes cours";
  }
}

function getFilteredCourses() {
  const q = document.getElementById("search-input").value.trim().toLowerCase();
  if (!q) return allCourses;
  return allCourses.filter(c => (c.fullname + " " + c.ue).toLowerCase().includes(q));
}

function renderCourses() {
  const container = document.getElementById("courses-container");
  const filtered = getFilteredCourses();
  const groups = new Map();
  for (const c of filtered) {
    if (!groups.has(c.ue)) groups.set(c.ue, []);
    groups.get(c.ue).push(c);
  }
  container.replaceChildren();
  for (const [ue, list] of groups.entries()) {
    const grp = document.createElement("div");
    grp.className = "ue-group";
    const hdr = document.createElement("div");
    hdr.className = "ue-header";
    const leftSpan = document.createElement("span");
    leftSpan.textContent = ue;
    const rightSpan = document.createElement("span");
    rightSpan.style.fontSize = "0.78rem";
    rightSpan.style.color = "#94a3b8";
    rightSpan.textContent = `${list.length} cours`;
    hdr.append(leftSpan, rightSpan);
    hdr.addEventListener("click", () => {
      const next = !list.every(c => selectedIds.has(c.id));
      for (const c of list) next ? selectedIds.add(c.id) : selectedIds.delete(c.id);
      renderCourses();
    });
    grp.appendChild(hdr);

    for (const c of list) {
      const row = document.createElement("label");
      row.className = "course-item";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = selectedIds.has(c.id);
      cb.addEventListener("change", () => {
        cb.checked ? selectedIds.add(c.id) : selectedIds.delete(c.id);
        updateCount();
      });
      const span = document.createElement("span");
      span.textContent = c.fullname;
      row.append(cb, span);
      grp.appendChild(row);
    }
    container.appendChild(grp);
  }
  updateCount();
}

function selectAllVisible(checked) {
  for (const c of getFilteredCourses()) {
    checked ? selectedIds.add(c.id) : selectedIds.delete(c.id);
  }
  renderCourses();
}

function updateCount() {
  document.getElementById("selected-count").textContent = selectedIds.size;
  document.getElementById("btn-download").disabled = selectedIds.size === 0;
}

async function startDownload() {
  const ids = Array.from(selectedIds);
  const output_dir = document.getElementById("output-dir").value.trim() || "./Cours_UNCHK";
  const inline_images = document.getElementById("inline-images").checked;
  setMsg("select-msg", "");
  try {
    await api("/api/download", { course_ids: ids, output_dir, inline_images });
    document.getElementById("step-progress").classList.remove("hidden");
    document.getElementById("done-actions").classList.add("hidden");
    setMsg("progress-msg", "");
    document.getElementById("step-progress").scrollIntoView({ behavior: "smooth" });
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(pollStatus, 650);
    pollStatus();
  } catch (e) {
    setMsg("select-msg", e.message, "error");
  }
}

async function pollStatus() {
  try {
    const st = await api("/api/status");
    document.getElementById("progress-fill").style.width = st.percent + "%";
    document.getElementById("st-courses").textContent = `${st.completed_courses}/${st.total_courses}`;
    document.getElementById("st-new").textContent = st.downloaded;
    document.getElementById("st-skip").textContent = st.skipped;
    document.getElementById("st-mb").textContent = st.mb + " Mo";

    const list = document.getElementById("log-list");
    const frag = document.createDocumentFragment();
    for (const act of st.active) {
      const row = document.createElement("div");
      row.className = "log-row active";
      const left = document.createElement("span");
      const sp = document.createElement("span");
      sp.className = "spinner";
      sp.style.width = "12px";
      sp.style.height = "12px";
      sp.style.verticalAlign = "-2px";
      sp.style.marginRight = "6px";
      left.append(sp, document.createTextNode(act));
      const right = document.createElement("span");
      right.style.color = "#fbbf24";
      right.textContent = "En cours...";
      row.append(left, right);
      frag.appendChild(row);
    }
    for (const fin of st.finished.slice().reverse()) {
      const mb = (fin.bytes / (1024 * 1024)).toFixed(2);
      const row = document.createElement("div");
      row.className = "log-row";
      const left = document.createElement("span");
      const b = document.createElement("b");
      b.textContent = fin.course;
      left.append(document.createTextNode("OK : "), b);
      const right = document.createElement("span");
      right.style.color = "#86efac";
      right.textContent = `${fin.downloaded} nouveaux, ${fin.skipped} à jour (${mb} Mo)`;
      row.append(left, right);
      frag.appendChild(row);
    }
    list.replaceChildren(frag);

    if (st.done && !st.running) {
      clearInterval(pollTimer);
      pollTimer = null;
      document.getElementById("done-actions").classList.remove("hidden");
      const errTxt = st.error_count ? ` (${st.error_count} erreur(s) mineure(s))` : " (0 erreur).";
      setMsg("progress-msg", `Terminé en ${st.elapsed}s. Dossier : ${st.output_dir}${errTxt}`, st.error_count ? "error" : "ok");
    }
  } catch (e) {
    clearInterval(pollTimer);
  }
}

async function openFolder() {
  try { await api("/api/open-folder", {}); } catch (e) {}
}

function backToSelect() {
  document.getElementById("step-select").scrollIntoView({ behavior: "smooth" });
}

async function shutdownApp() {
  try { await api("/api/shutdown", {}); } catch (e) {}
  const wrap = document.createElement("div");
  wrap.style.cssText = "display:grid;place-items:center;height:100vh;color:#94a3b8;font-family:sans-serif;text-align:center;";
  const box = document.createElement("div");
  const h2 = document.createElement("h2");
  h2.style.cssText = "color:#4ade80;margin-bottom:8px;";
  h2.textContent = "Serveur local arrêté";
  const p = document.createElement("p");
  p.textContent = "Tu peux fermer cet onglet en toute sécurité.";
  box.append(h2, p);
  wrap.appendChild(box);
  document.body.replaceChildren(wrap);
}

// Liaison des événements sans attributs inline (compatible CSP stricte avec nonce)
document.getElementById("btn-quit").addEventListener("click", shutdownApp);
document.getElementById("btn-toggle-eye").addEventListener("click", toggleSession);
document.getElementById("btn-connect").addEventListener("click", connectMoodle);
document.getElementById("search-input").addEventListener("input", renderCourses);
document.getElementById("btn-select-all").addEventListener("click", () => selectAllVisible(true));
document.getElementById("btn-select-none").addEventListener("click", () => selectAllVisible(false));
document.getElementById("btn-download").addEventListener("click", startDownload);
document.getElementById("btn-open-folder").addEventListener("click", openFolder);
document.getElementById("btn-back-select").addEventListener("click", backToSelect);
</script>
</body>
</html>
"""

NOT_FOUND_HTML = """<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>404 : Page introuvable | unchk-offline</title>
<style>body{background:#060b16;color:#f1f5f9;font-family:"IBM Plex Sans","Segoe UI",sans-serif;display:grid;place-items:center;min-height:100vh;margin:0;text-align:center;}
a{color:#38bdf8;text-decoration:none;font-weight:700;}</style></head>
<body><div><h1 style="font-size:3rem;margin-bottom:0.5rem;">404</h1><p style="color:#94a3b8;margin-bottom:1.2rem;">Cette page n'existe pas sur le serveur local unchk-offline.</p><a href="/">Retour à l'accueil</a></div></body></html>"""


def launch_gui(port: int = 8765, default_output: str = "./Cours_UNCHK"):
    state = AppState(default_output=default_output)
    chosen_port = find_free_port(port)
    allowed_hosts = set()
    allowed_origins = set()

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
                page = (
                    HTML_TEMPLATE.replace("__VERSION__", core.__version__)
                    .replace("__APP_TOKEN__", state.token)
                    .replace("__CSP_NONCE__", nonce)
                    .replace("__DEFAULT_OUTPUT__", html_lib.escape(state.default_output))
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
            elif self.path == "/api/status":
                if not self._check_origin_and_token():
                    return
                self._send_json(200, state.snapshot())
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
                    clean_list = [
                        {
                            "id": c["id"],
                            "fullname": html_lib.unescape(c.get("fullname") or ""),
                            "ue": html_lib.unescape(c.get("coursecategory") or "Autres Cours"),
                        }
                        for c in courses
                    ]
                    self._send_json(200, {"base_url": client.base_url, "courses": clean_list})
                except Exception as err:
                    self._send_json(400, {"error": str(err)})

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
                    inline_images = bool(body.get("inline_images", True))
                    client = state.client

                state.reset_job(len(chosen), out_dir)

                def worker():
                    out_root = Path(out_dir)
                    out_root.mkdir(parents=True, exist_ok=True)

                    def on_start(cname):
                        with state.lock:
                            state.active_courses.append(cname)

                    def on_file(dl_d, sk_d, b_d):
                        with state.lock:
                            state.downloaded += dl_d
                            state.skipped += sk_d
                            state.bytes_total += b_d

                    def on_done(stats):
                        with state.lock:
                            if stats["course"] in state.active_courses:
                                state.active_courses.remove(stats["course"])
                            state.completed_courses += 1
                            state.finished_courses.append(stats)
                            state.errors.extend(stats["errors"])

                    try:
                        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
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
                        with state.lock:
                            state.elapsed = time.time() - state.started_at
                            state.running = False
                            state.done = True

                threading.Thread(target=worker, daemon=True).start()
                self._send_json(200, {"started": len(chosen)})

            elif self.path == "/api/open-folder":
                try:
                    open_folder_in_os(state.output_dir)
                    self._send_json(200, {"ok": True})
                except Exception:
                    self._send_json(500, {"error": "Impossible d'ouvrir le dossier local."})

            elif self.path == "/api/shutdown":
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
