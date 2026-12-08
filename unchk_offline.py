#!/usr/bin/env python3
"""
unchk-offline : Télécharge et organise proprement hors-ligne tes cours Moodle (UN-CHK).

Zéro dépendance externe (100 % bibliothèque standard Python 3.8+).
Compatible Windows, macOS, Linux et WSL.

Modes disponibles :
  - Mode Terminal animé (couleurs UN-CHK) : python unchk_offline.py
  - Mode Interface graphique locale       : python unchk_offline.py --gui
"""
import argparse
import base64
import concurrent.futures
import datetime
import getpass
import html as html_lib
import ipaddress
import json
import mimetypes
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

__version__ = "2.2.0"
GITHUB_RELEASE_API_URL = "https://api.github.com/repos/Tarikshiba/unchk-offline/releases/latest"
GITHUB_RELEASES_PAGE = "https://github.com/Tarikshiba/unchk-offline/releases/latest"
GITHUB_ANNOUNCEMENTS_URL = "https://raw.githubusercontent.com/Tarikshiba/unchk-offline/main/announcements.json"
SUPPORT_WHATSAPP_NUMBER = "221786800112"
SUPPORT_EMAIL = "Bitoxou@gmail.com"
MAX_META_JSON_BYTES = 64 * 1024

MAX_WIN_PATH = 240
MAX_DOWNLOAD_BYTES = 150 * 1024 * 1024        # 150 Mo max par document chargé en RAM
MAX_VIDEO_BYTES = 4 * 1024 * 1024 * 1024      # 4 Go max par vidéo BigBlueButton (en flux disque)
MAX_CHAT_XML_BYTES = 10 * 1024 * 1024         # 10 Mo max pour video.xml (chat BBB)
VIDEO_CHUNK_BYTES = 256 * 1024                # Blocs de 256 Ko pour le téléchargement en flux
WATCH_DEFAULT_MINUTES = 25
WATCH_MIN_MINUTES = 5
WATCH_MAX_MINUTES = 120
SESSION_COOKIE_RE = re.compile(r"^[A-Za-z0-9._-]{8,128}$")
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
GITHUB_REPO = "Tarikshiba/unchk-offline"

UN_CHK_PROMOS = [
    {"id": "P13", "label": "Promo 13"},
    {"id": "P12", "label": "Promo 12"},
    {"id": "P11", "label": "Promo 11"},
    {"id": "P10", "label": "Promo 10"},
    {"id": "P14", "label": "Promo 14"},
    {"id": "OTHER", "label": "Autre promo"},
]

UN_CHK_FILIERES = [
    # Pôle STN (Sciences, Technologies et Numérique)
    {"id": "SIMAC", "label": "SIMAC (Cybersécurité & Maths)", "pole": "STN"},
    {"id": "IDA", "label": "IDA / DA (Développement d'applications : web, mobile, gaming)", "pole": "STN"},
    {"id": "MAI", "label": "MAI (Mathématiques Appliquées et Informatique)", "pole": "STN"},
    {"id": "MIC", "label": "MIC (Multimédia, Internet et Communication)", "pole": "STN"},
    {"id": "AGN", "label": "AGN (Arts Graphiques et Numériques)", "pole": "STN"},
    {"id": "CD", "label": "CD (Communication Digitale)", "pole": "STN"},
    # Pôle SEJA (Sciences Économiques, Juridiques et de l'Administration)
    {"id": "SEG", "label": "SEG (Sciences Économiques et de Gestion)", "pole": "SEJA"},
    {"id": "SJPA", "label": "SJPA / Sciences Juridiques", "pole": "SEJA"},
    {"id": "SP", "label": "Science Politique", "pole": "SEJA"},
    {"id": "AES", "label": "AES (Administration Économique et Sociale)", "pole": "SEJA"},
    {"id": "LT", "label": "Droit et Informatique (Legal Tech)", "pole": "SEJA"},
    # Pôle LSHE (Lettres, Sciences Humaines et de l'Éducation)
    {"id": "ANG", "label": "Anglais (ANG)", "pole": "LSHE"},
    {"id": "SE", "label": "Sciences de l'Éducation", "pole": "LSHE"},
    {"id": "SOC", "label": "Sociologie", "pole": "LSHE"},
    # Autre / Master
    {"id": "OTHER", "label": "Autre filière / Master", "pole": "OTHER"},
]

KNOWN_PLATFORMS = [
    {
        "name": "PROMO P13 STN",
        "promo": "P13",
        "pole": "STN",
        "url": "https://istne0fgp135.unchk.sn",
    },
]


# ------------------------- Préférences locales & Catalogue UN-CHK -------------------------

def _local_config_path() -> Path:
    return Path.home() / ".unchk-offline" / "config.json"


def get_filiere_pole(filiere_id: str) -> str:
    fid = (filiere_id or "").strip().upper()
    for f in UN_CHK_FILIERES:
        if f["id"] == fid:
            return f["pole"]
    return "OTHER"


def load_local_config() -> dict:
    """Charge les préférences locales non sensibles (promo, filière, URL, dossier ; jamais de cookie)."""
    default = {
        "last_promo": "",
        "last_filiere": "",
        "last_url": "",
        "last_output": "",
        "saved_platforms": [],
        "paused_job": None,
        "dismissed_update_version": "",
        "dismissed_announcement_id": "",
    }
    p = _local_config_path()
    if not p.exists():
        return default
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return default
        saved = []
        for item in data.get("saved_platforms", []):
            if isinstance(item, dict) and isinstance(item.get("url"), str) and item["url"].startswith("https://"):
                saved.append(
                    {
                        "name": str(item.get("name") or item["url"])[:80],
                        "url": item["url"].rstrip("/"),
                        "promo": str(item.get("promo") or "")[:16],
                        "filiere": str(item.get("filiere") or "")[:16],
                        "pole": str(item.get("pole") or "")[:16],
                    }
                )
        return {
            "last_promo": str(data.get("last_promo") or "")[:16],
            "last_filiere": str(data.get("last_filiere") or "")[:16],
            "last_url": str(data.get("last_url") or "")[:200],
            "last_output": str(data.get("last_output") or "")[:300],
            "saved_platforms": saved[:20],
            "paused_job": _sanitize_paused_job(data.get("paused_job")),
            "dismissed_update_version": str(data.get("dismissed_update_version") or "")[:24],
            "dismissed_announcement_id": str(data.get("dismissed_announcement_id") or "")[:48],
        }
    except Exception:
        return default


def save_local_config(cfg: dict):
    """Enregistre uniquement les préférences locales non sensibles dans ~/.unchk-offline/config.json."""
    try:
        p = _local_config_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        clean = {
            "last_promo": str(cfg.get("last_promo") or "")[:16],
            "last_filiere": str(cfg.get("last_filiere") or "")[:16],
            "last_url": str(cfg.get("last_url") or "")[:200],
            "last_output": str(cfg.get("last_output") or "")[:300],
            "saved_platforms": [
                {
                    "name": str(it.get("name") or "")[:80],
                    "url": str(it.get("url") or "").rstrip("/")[:200],
                    "promo": str(it.get("promo") or "")[:16],
                    "filiere": str(it.get("filiere") or "")[:16],
                    "pole": str(it.get("pole") or "")[:16],
                }
                for it in cfg.get("saved_platforms", [])[:20]
                if isinstance(it, dict) and str(it.get("url") or "").startswith("https://")
            ],
            "paused_job": _sanitize_paused_job(cfg.get("paused_job")),
            "dismissed_update_version": str(cfg.get("dismissed_update_version") or "")[:24],
            "dismissed_announcement_id": str(cfg.get("dismissed_announcement_id") or "")[:48],
        }
        tmp = p.with_name("config.json.tmp")
        tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
        if os.name != "nt":
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        os.replace(tmp, p)
    except Exception:
        pass


def resolve_platform_for_selection(promo_id: str, filiere_id: str) -> dict:
    """Résout (promo, filière) -> pôle -> plateforme Moodle si connue officiellement ou mémorisée localement."""
    pid = (promo_id or "").strip().upper()
    fid = (filiere_id or "").strip().upper()
    pole = get_filiere_pole(fid)
    if pid and pole and pole != "OTHER":
        for pf in KNOWN_PLATFORMS:
            if pf.get("promo") == pid and pf.get("pole") == pole:
                return {
                    "found": True,
                    "official": True,
                    "name": pf["name"],
                    "url": pf["url"].rstrip("/"),
                    "pole": pole,
                }
    cfg = load_local_config()
    for it in cfg.get("saved_platforms", []):
        if pid and fid and it.get("promo") == pid and it.get("filiere") == fid:
            return {
                "found": True,
                "official": False,
                "name": it["name"],
                "url": it["url"].rstrip("/"),
                "pole": pole,
            }
        if pid and pole != "OTHER" and it.get("promo") == pid and it.get("pole") == pole:
            return {
                "found": True,
                "official": False,
                "name": it["name"],
                "url": it["url"].rstrip("/"),
                "pole": pole,
            }
    return {"found": False, "official": False, "name": "", "url": "", "pole": pole}


def remember_platform(base_url: str, site_name: str = "", promo: str = "", filiere: str = ""):
    cfg = load_local_config()
    norm = (base_url or "").rstrip("/")
    if not norm.startswith("https://"):
        return
    cfg["last_url"] = norm
    pid = (promo or "").strip().upper()
    fid = (filiere or "").strip().upper()
    pole = get_filiere_pole(fid) if fid else ""
    if pid:
        cfg["last_promo"] = pid
    if fid:
        cfg["last_filiere"] = fid
    label = (site_name or "").strip() or urllib.parse.urlparse(norm).hostname or norm
    existing = [it for it in cfg["saved_platforms"] if it["url"].lower() != norm.lower()]
    existing.insert(0, {"name": label[:80], "url": norm, "promo": pid, "filiere": fid, "pole": pole})
    cfg["saved_platforms"] = existing[:20]
    save_local_config(cfg)


def _sanitize_paused_job(raw) -> dict | None:
    """Valide et filtre strictement un état de reprise local (zéro secret/cookie autorisé)."""
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind") or "").strip()
    if kind not in ("download", "videos"):
        return None
    base_url = str(raw.get("base_url") or "").strip().rstrip("/")
    if base_url and not base_url.startswith("https://"):
        return None
    out_dir = str(raw.get("output_dir") or "").strip()[:300]
    if not out_dir:
        return None
    cids = [int(x) for x in (raw.get("course_ids") or [])[:200] if isinstance(x, int) or (isinstance(x, str) and x.isdigit())]
    rkeys = [str(x)[:64] for x in (raw.get("recording_keys") or [])[:200] if isinstance(x, str) and ":" in x]
    snums = [int(x) for x in (raw.get("section_numbers") or [])[:100] if isinstance(x, int) or (isinstance(x, str) and x.isdigit())]
    if kind == "download" and not cids:
        return None
    if kind == "videos" and not rkeys:
        return None
    try:
        pct = max(0.0, min(99.9, float(raw.get("percent") or 0.0)))
    except (TypeError, ValueError):
        pct = 0.0
    return {
        "kind": kind,
        "label": str(raw.get("label") or "")[:140],
        "base_url": base_url[:200],
        "output_dir": out_dir,
        "course_ids": cids,
        "recording_keys": rkeys,
        "section_numbers": snums,
        "include_recordings": bool(raw.get("include_recordings", False)),
        "inline_images": bool(raw.get("inline_images", True)),
        "include_chat": bool(raw.get("include_chat", True)),
        "force_redownload": bool(raw.get("force_redownload", False)),
        "percent": round(pct, 1),
        "saved_at": str(raw.get("saved_at") or "")[:32],
    }


def save_paused_job(job: dict | None):
    cfg = load_local_config()
    cfg["paused_job"] = _sanitize_paused_job(job) if job else None
    save_local_config(cfg)


def clear_paused_job():
    cfg = load_local_config()
    if cfg.get("paused_job") is not None:
        cfg["paused_job"] = None
        save_local_config(cfg)


def dismiss_update_notice(version: str = "", announcement_id: str = ""):
    """Mémorise localement qu'une version ou annonce a déjà été lue/masquée."""
    cfg = load_local_config()
    changed = False
    if version:
        cfg["dismissed_update_version"] = str(version).strip()[:24]
        changed = True
    if announcement_id:
        cfg["dismissed_announcement_id"] = str(announcement_id).strip()[:48]
        changed = True
    if changed:
        save_local_config(cfg)


def parse_semver(version_str: str) -> tuple:
    """Convertit 'v2.4.0' ou '2.4.1' en tuple d'entiers comparable (2, 4, 0)."""
    nums = re.findall(r"\d+", str(version_str or ""))
    if not nums:
        return (0, 0, 0)
    vals = [int(x) for x in nums[:3]]
    while len(vals) < 3:
        vals.append(0)
    return tuple(vals)


def is_newer_version(remote_version: str, local_version: str = __version__) -> bool:
    return parse_semver(remote_version) > parse_semver(local_version)


def _clean_release_notes(raw_body: str, max_lines: int = 8) -> list:
    """Extrait des puces lisibles en texte brut depuis les notes Markdown d'une release GitHub."""
    lines = []
    for raw in str(raw_body or "").splitlines():
        txt = raw.strip()
        if not txt or txt.startswith("<!--") or txt.startswith("---"):
            continue
        txt = re.sub(r"^#{1,6}\s*", "", txt)
        txt = re.sub(r"^[-*•]\s*", "", txt)
        txt = re.sub(r"\*\*([^*]+)\*\*", r"\1", txt)
        txt = re.sub(r"`([^`]+)`", r"\1", txt)
        txt = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", txt)
        txt = re.sub(r"\s+", " ", txt).strip()
        if txt and len(txt) >= 3:
            lines.append(txt[:180])
        if len(lines) >= max_lines:
            break
    return lines


def _fetch_public_github_json(url: str, timeout: float = 3.5):
    """Récupère un petit JSON public sur GitHub (HTTPS strict, zéro cookie, taille plafonnée, silence hors-ligne)."""
    allowed_hosts = {"api.github.com", "raw.githubusercontent.com", "github.com"}
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme.lower() != "https" or parsed.netloc.lower() not in allowed_hosts:
            return None
        validate_remote_url(url)
        ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        op = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), _SafeRedirectHandler())
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": f"unchk-offline/{__version__}",
                "Accept": "application/vnd.github+json, application/json",
            },
        )
        with op.open(req, timeout=timeout) as resp:
            raw = resp.read(MAX_META_JSON_BYTES + 1)
            if len(raw) > MAX_META_JSON_BYTES:
                return None
            data = json.loads(raw.decode("utf-8", errors="replace"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def _sanitize_public_link(url: str) -> str:
    u = str(url or "").strip()
    allowed_prefixes = (
        "https://github.com/Tarikshiba/unchk-offline",
        "https://tarikshiba.github.io",
    )
    if any(u.startswith(pref) for pref in allowed_prefixes):
        return u[:260]
    return ""


def check_updates_and_announcements(timeout: float = 3.5, include_dismissed: bool = False) -> dict:
    """Vérifie en douceur (sans bloquer) les nouvelles releases GitHub et les annonces Bitox."""
    cfg = load_local_config()
    dismissed_ver = "" if include_dismissed else (cfg.get("dismissed_update_version") or "")
    dismissed_ann = "" if include_dismissed else (cfg.get("dismissed_announcement_id") or "")

    result = {
        "current_version": __version__,
        "update": None,
        "announcement": None,
    }

    rel = _fetch_public_github_json(GITHUB_RELEASE_API_URL, timeout=timeout)
    if isinstance(rel, dict) and not rel.get("draft") and not rel.get("prerelease"):
        tag = str(rel.get("tag_name") or "").strip()
        clean_ver = tag.lstrip("vV")
        if clean_ver and is_newer_version(clean_ver, __version__) and clean_ver != dismissed_ver:
            dl_url = _sanitize_public_link(rel.get("html_url") or "") or GITHUB_RELEASES_PAGE
            result["update"] = {
                "version": clean_ver,
                "title": str(rel.get("name") or f"Version {clean_ver}")[:100],
                "notes": _clean_release_notes(rel.get("body") or "", max_lines=6),
                "download_url": dl_url,
            }

    ann = _fetch_public_github_json(GITHUB_ANNOUNCEMENTS_URL, timeout=timeout)
    if isinstance(ann, dict) and ann.get("active") is True:
        ann_id = str(ann.get("id") or "").strip()[:48]
        ann_msg = str(ann.get("message") or "").strip()[:600]
        if ann_id and ann_msg and ann_id != dismissed_ann:
            min_v = str(ann.get("min_version") or "").strip()
            max_v = str(ann.get("max_version") or "").strip()
            in_range = True
            if min_v and parse_semver(__version__) < parse_semver(min_v):
                in_range = False
            if max_v and parse_semver(__version__) > parse_semver(max_v):
                in_range = False
            if in_range:
                lvl = str(ann.get("level") or "info").strip().lower()
                if lvl not in ("info", "warning"):
                    lvl = "info"
                result["announcement"] = {
                    "id": ann_id,
                    "title": str(ann.get("title") or "Message de Bitox")[:100],
                    "message": ann_msg,
                    "level": lvl,
                    "link_label": str(ann.get("link_label") or "")[:60],
                    "link_url": _sanitize_public_link(ann.get("link_url") or ""),
                }

    return result


def sanitize_report_text(raw: str) -> str:
    """Masque tout cookie ou chemin utilisateur personnel avant partage d'un rapport de bug."""
    txt = str(raw or "")
    txt = re.sub(r"MoodleSession\s*=\s*[^\s;&\"']+", "MoodleSession=<masque>", txt, flags=re.I)
    txt = re.sub(r"[A-Za-z]:\\Users\\[^\\/\s]+", r"C:\\Users\\<perso>", txt)
    txt = re.sub(r"/(?:Users|home)/[^/\s]+", "/home/<perso>", txt)
    return txt


def build_bug_report_links(
    promo: str = "",
    filiere: str = "",
    base_url: str = "",
    action_label: str = "Terminal",
    errors: list = None,
) -> dict:
    """Construit un rapport pré-rempli et les liens WhatsApp/Email sécurisés vers Bitox."""
    host = urllib.parse.urlparse(base_url).netloc if base_url else "Non connecté"
    lines = [
        f"Salut Bitox, j'ai un souci sur unchk-offline (v{__version__}, mode terminal).",
        "",
        f"- Promo : {promo or 'Non renseignée'}",
        f"- Filière : {filiere or 'Non renseignée'}",
        f"- Plateforme : {host or 'Non connecté'}",
        f"- Action : {action_label}",
        f"- Système : {sys.platform}",
    ]
    if errors:
        lines.extend(["", "Détails techniques :"])
        for e in list(errors)[:6]:
            lines.append(f"- {sanitize_report_text(e)}")
    else:
        lines.extend(["", "Description du bug : "])
    body = "\n".join(lines)
    if len(body) > 1400:
        body = body[:1380] + "\n... (tronqué)"
    subject = f"[unchk-offline v{__version__}] Signalement ({filiere or 'UN-CHK'})"
    return {
        "body": body,
        "whatsapp_url": f"https://wa.me/{SUPPORT_WHATSAPP_NUMBER}?text={urllib.parse.quote(body)}",
        "email_url": f"mailto:{SUPPORT_EMAIL}?subject={urllib.parse.quote(subject)}&body={urllib.parse.quote(body)}",
    }


def remember_output_dir(output_dir: str):
    clean = (output_dir or "").strip()
    if not clean:
        return
    cfg = load_local_config()
    cfg["last_output"] = clean
    save_local_config(cfg)


def get_all_platforms() -> list:
    """Fusionne le catalogue officiel UN-CHK et les plateformes mémorisées localement."""
    cfg = load_local_config()
    seen = set()
    merged = []
    for item in KNOWN_PLATFORMS:
        u = item["url"].rstrip("/")
        seen.add(u.lower())
        merged.append(
            {
                "name": item["name"],
                "url": u,
                "promo": item.get("promo", ""),
                "pole": item.get("pole", ""),
                "filiere": "",
                "official": True,
            }
        )
    for item in cfg.get("saved_platforms", []):
        u = item["url"].rstrip("/")
        if u.lower() not in seen:
            seen.add(u.lower())
            merged.append(
                {
                    "name": item["name"],
                    "url": u,
                    "promo": item.get("promo", ""),
                    "pole": item.get("pole", ""),
                    "filiere": item.get("filiere", ""),
                    "official": False,
                }
            )
    return merged


def is_official_platform(base_url: str) -> bool:
    norm = (base_url or "").rstrip("/").lower()
    return any(p["url"].rstrip("/").lower() == norm for p in KNOWN_PLATFORMS)


def build_github_platform_issue_url(base_url: str, site_name: str = "") -> str:
    """Construit un lien d'issue GitHub pré-rempli si la plateforme *.unchk.sn manque au catalogue officiel."""
    norm = (base_url or "").rstrip("/")
    if not norm or is_official_platform(norm):
        return ""
    host = (urllib.parse.urlparse(norm).hostname or "").lower()
    if not host.endswith(".unchk.sn") or host == "ent.unchk.sn":
        return ""
    label = (site_name or host).strip()[:80]
    title = f"Ajout plateforme : {label}"
    body = (
        "Proposition d'ajout au menu des plateformes UN-CHK connues :\n\n"
        f"- **Nom affiché par Moodle :** {label}\n"
        f"- **URL :** `{norm}`\n\n"
        "*(Aucune donnée personnelle ni cookie MoodleSession inclus.)*\n"
    )
    qs = urllib.parse.urlencode({"title": title, "body": body})
    return f"https://github.com/{GITHUB_REPO}/issues/new?{qs}"


def extract_moodle_site_name(html: str) -> str:
    """Lit le nom officiel de la plateforme dans le HTML Moodle (ex: PROMO P13 STN)."""
    m = re.search(r'<span[^>]+class="[^"]*\bsitename\b[^"]*"[^>]*>(.*?)</span>', html, re.S | re.I)
    if m:
        name = re.sub(r"<[^>]+>", "", html_lib.unescape(m.group(1))).strip()
        if name:
            return name[:80]
    m2 = re.search(r'data-region="site-home-link"[^>]*title="([^"]+)"', html, re.I)
    if m2:
        name = html_lib.unescape(m2.group(1)).strip()
        if name:
            return name[:80]
    m3 = re.search(r"<title>[^<]*\|\s*([^|<]+)</title>", html, re.I)
    if m3:
        name = html_lib.unescape(m3.group(1)).strip()
        if name:
            return name[:80]
    return ""


# ------------------------- Couleurs & Animations Terminal UN-CHK -------------------------

def _enable_windows_ansi() -> bool:
    """Active les séquences ANSI TrueColor dans l'invite de commandes Windows (CMD/PowerShell)."""
    if not sys.stdout.isatty():
        return False
    if os.environ.get("NO_COLOR"):
        return False
    if os.name != "nt":
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
            return True
    except Exception:
        pass
    return "WT_SESSION" in os.environ or "ANSICON" in os.environ


USE_COLOR = _enable_windows_ansi()


def _rgb(r: int, g: int, b: int) -> str:
    return f"\033[38;2;{r};{g};{b}m" if USE_COLOR else ""


# Palette officielle du logo UN-CHK
C_BLUE = _rgb(0, 114, 188)      # #0072BC : Bleu UN-CHK
C_GREEN = _rgb(0, 166, 81)      # #00A651 : Vert UN-CHK
C_ORANGE = _rgb(247, 148, 29)   # #F7941D : Orange UN-CHK
C_CYAN = _rgb(56, 189, 248)     # Accent lumineux
C_RED = _rgb(239, 68, 68)       # Erreur
C_DIM = "\033[2m" if USE_COLOR else ""
C_BOLD = "\033[1m" if USE_COLOR else ""
C_RESET = "\033[0m" if USE_COLOR else ""

BANNER_LINES = [
    r"   _   _ _   _        ____ _   _ _  __   ___  _____ _____ ",
    r"  | | | | \ | |      / ___| | | | |/ /  / _ \|  ___|  ___|",
    r"  | | | |  \| |_____| |   | |_| | ' /  | | | | |_  | |_   ",
    r"  | |_| | |\  |_____| |___|  _  | . \  | |_| |  _| |  _|  ",
    r"   \___/|_| \_|      \____|_| |_|_|\_\  \___/|_|   |_|    ",
]


def _colorize_unchk_line(line: str) -> str:
    """Applique un dégradé fluide Bleu -> Vert -> Orange (couleurs du logo UN-CHK) sur une ligne."""
    if not USE_COLOR:
        return line
    out = []
    n = max(1, len(line) - 1)
    for i, ch in enumerate(line):
        if ch == " ":
            out.append(" ")
            continue
        t = i / n
        # Interpolation linéaire : Bleu (0,114,188) -> Vert (0,166,81) -> Orange (247,148,29)
        if t < 0.5:
            k = t * 2.0
            r = int(0 + (0 - 0) * k)
            g = int(114 + (166 - 114) * k)
            b = int(188 + (81 - 188) * k)
        else:
            k = (t - 0.5) * 2.0
            r = int(0 + (247 - 0) * k)
            g = int(166 + (148 - 166) * k)
            b = int(81 + (29 - 81) * k)
        out.append(f"\033[38;2;{r};{g};{b}m{ch}")
    out.append(C_RESET)
    return "".join(out)


def print_banner(animate: bool = True):
    sep = f"{C_BLUE}{'=' * 20}{C_GREEN}{'=' * 22}{C_ORANGE}{'=' * 20}{C_RESET}"
    print()
    print(sep)
    for line in BANNER_LINES:
        print(f"{C_BOLD}{_colorize_unchk_line(line)}")
        if animate and USE_COLOR:
            time.sleep(0.055)
    subtitle = (
        f"  {C_BLUE}{C_BOLD}unchk-offline{C_RESET} {C_GREEN}v{__version__}{C_RESET} "
        f"{C_DIM}:{C_RESET} {C_ORANGE}Sauvegarde hors-ligne Moodle UN-CHK{C_RESET}"
    )
    print()
    print(subtitle)
    print(sep)
    print()


class Spinner:
    """Spinner Braille animé aux couleurs de l'UN-CHK pendant les opérations réseau."""

    FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
    COLORS = (C_BLUE, C_GREEN, C_ORANGE)

    def __init__(self, message: str, animate: bool = True):
        self.message = message
        self.animate = animate and USE_COLOR
        self._stop = threading.Event()
        self._thread = None

    def __enter__(self):
        if not self.animate:
            print(f"  {C_BLUE}•{C_RESET} {self.message}...", flush=True)
            return self
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def _run(self):
        idx = 0
        while not self._stop.is_set():
            frame = self.FRAMES[idx % len(self.FRAMES)]
            color = self.COLORS[(idx // 4) % len(self.COLORS)]
            sys.stdout.write(f"\r  {color}{frame}{C_RESET} {self.message}...")
            sys.stdout.flush()
            idx += 1
            time.sleep(0.08)

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=0.5)
            sys.stdout.write("\r" + " " * (len(self.message) + 12) + "\r")
            sys.stdout.flush()
        if exc_type is None:
            print(f"  {C_GREEN}✔{C_RESET}  {self.message}")
        else:
            print(f"  {C_RED}✖{C_RESET}  {self.message}")


def format_speed(speed_bps: float) -> str:
    """Formate un débit en Ko/s (< 1 Mo/s) ou Mo/s pour qu'un débit lent reste toujours lisible."""
    if not speed_bps or speed_bps <= 0:
        return ""
    if speed_bps >= 1024 * 1024:
        return f"{speed_bps / (1024 * 1024):.1f} Mo/s"
    return f"{max(1, int(round(speed_bps / 1024)))} Ko/s"


def format_user_error(raw_error: str) -> dict:
    """Traduit une erreur réseau/HTTP/système en explication claire pour l'étudiant tout en gardant le détail technique."""
    detail = str(raw_error or "").strip()
    low = detail.lower()
    if any(k in low for k in (
        "10060", "timed out", "timeout", "10054", "10053",
        "connectionreset", "remotedisconnected", "incompleteread",
        "téléchargement incomplet", "broken pipe", "eof occurred",
    )):
        summary = (
            "Connexion interrompue ou serveur UN-CHK trop lent à répondre. "
            "Tes données déjà reçues sont conservées (.part) pour reprendre exactement ici."
        )
    elif any(k in low for k in ("11001", "getaddrinfo", "nameresolution", "temporary failure in name", "network is unreachable")):
        summary = "Pas d'accès Internet ou serveur introuvable. Vérifie ta connexion puis reprends le téléchargement."
    elif any(k in low for k in ("expir", "http error 401", "http error 403", "session moodle")):
        summary = "Ta session Moodle a expiré ou l'accès a été refusé. Reconnecte-toi sur Moodle puis colle un nouveau MoodleSession."
    elif any(k in low for k in ("http error 500", "http error 502", "http error 503", "http error 504")):
        summary = "Le serveur Moodle ou BigBlueButton a un souci temporaire. Réessaie dans quelques minutes."
    elif "http error 404" in low:
        summary = "Vidéo ou fichier introuvable sur le serveur (peut-être déplacé ou supprimé)."
    elif "lecteur vidéo bigbluebutton" in low:
        if any(k in low for k in ("groupe", "accès", "permission", "autoris", "interdit")):
            summary = "Moodle refuse l'accès à cet enregistrement (peut-être réservé à un autre groupe de TD)."
        else:
            summary = (
                "Impossible d'ouvrir cet enregistrement BigBlueButton sur Moodle "
                "(séance peut-être expirée, supprimée ou dans un format particulier)."
            )
    elif any(k in low for k in ("permissionerror", "winerror 32", "winerror 5", "no space left", "errno 28", "errno 13")):
        summary = "Impossible d'écrire dans ce dossier (vérifie l'espace disque libre ou si un fichier est ouvert ailleurs)."
    else:
        summary = "Une erreur est survenue pendant le transfert. Tes fichiers déjà reçus restent conservés."
    return {"summary": summary, "detail": detail}


class TerminalProgress:
    """Progression temps réel fixe avec portrait Bitox HD TrueColor (zéro wrap terminal)."""

    def __init__(self, total_courses: int, animate: bool = True, unit_label: str = "cours"):
        self.total = max(1, total_courses)
        self.unit_label = unit_label
        self.done = 0
        self.downloaded = 0
        self.skipped = 0
        self.bytes_total = 0
        self.active = set()
        self.active_videos = {}  # key -> {"course", "filename", "done", "total", "speed"}
        self.animate = animate and sys.stdout.isatty()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._tick = 0
        self._drawn_lines = 0
        self._paused = False
        self._failed = False
        self._finished = False
        self._last_pct = 0.0

    def start(self):
        if self.animate:
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()

    def _erase_block_unlocked(self):
        if self._drawn_lines > 0:
            sys.stdout.write(f"\033[{self._drawn_lines}A\r")
            for _ in range(self._drawn_lines):
                sys.stdout.write("\033[K\n")
            sys.stdout.write(f"\033[{self._drawn_lines}A\r")
            sys.stdout.flush()
            self._drawn_lines = 0

    def _draw_block_unlocked(self, done: bool = False, paused: bool = False, failed: bool = False):
        lines = self._build_lines_unlocked(done=done, paused=paused, failed=failed)
        if self._drawn_lines > 0:
            sys.stdout.write(f"\033[{self._drawn_lines}A\r")
        buf = []
        for line in lines:
            buf.append(f"{line}\033[K\n")
        extra = self._drawn_lines - len(lines)
        for _ in range(max(0, extra)):
            buf.append("\033[K\n")
        sys.stdout.write("".join(buf))
        if extra > 0:
            sys.stdout.write(f"\033[{extra}A\r")
        sys.stdout.flush()
        self._drawn_lines = len(lines)

    def stop(self, paused: bool = False, failed: bool = False):
        self._paused = paused
        self._failed = failed and not paused
        self._finished = (not paused) and (not failed)
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=0.8)
        if self.animate:
            with self._lock:
                self._draw_block_unlocked(done=self._finished, paused=self._paused, failed=self._failed)

    def course_started(self, name: str):
        with self._lock:
            self.active.add(name)

    def file_progress(self, downloaded_delta: int = 0, skipped_delta: int = 0, bytes_delta: int = 0):
        with self._lock:
            self.downloaded += downloaded_delta
            self.skipped += skipped_delta
            self.bytes_total += bytes_delta

    def video_progress(self, course_name: str, filename: str, done_bytes: int, total_bytes: int, speed_bps: float):
        with self._lock:
            key = f"{course_name}::{filename}"
            self.active_videos[key] = {
                "course": course_name,
                "filename": filename,
                "done": done_bytes,
                "total": total_bytes,
                "speed": speed_bps,
            }
            self._compute_percent_unlocked(done=False)

    def video_finished(
        self,
        course_name: str,
        filename: str,
        skipped: bool = False,
        size_bytes: int = 0,
        rid: str = "",
        error: str = "",
    ):
        with self._lock:
            if filename:
                self.active_videos.pop(f"{course_name}::{filename}", None)
            if self.unit_label == "vidéos" and not error:
                self.done = min(self.total, self.done + 1)
            self._compute_percent_unlocked(done=False)

    def section_finished(self, course_folder: str, sec_num: int, sec_folder_name: str):
        with self._lock:
            if self.unit_label == "chapitres":
                self.done = min(self.total, self.done + 1)
            self._compute_percent_unlocked(done=False)

    def course_finished(self, stats: dict):
        with self._lock:
            # Capture le dernier pourcentage réel avant de vider la vidéo active
            self._compute_percent_unlocked(done=False)
            cname = stats["course"]
            is_cancelled = bool(stats.get("cancelled"))
            err_n = len(stats["errors"])
            is_total_fail = (err_n > 0) and (stats["downloaded"] == 0) and (stats["skipped"] == 0)
            self.active.discard(cname)
            self.active_videos = {
                k: v for k, v in self.active_videos.items()
                if v["course"] != cname and sanitize_name(v["course"], max_len=60) != cname
            }
            if self.unit_label == "cours" and not is_cancelled and not is_total_fail:
                self.done = min(self.total, self.done + 1)
            mb = stats["bytes"] / (1024 * 1024)
            err_txt = f" {C_RED}({err_n} err){C_RESET}" if err_n else ""
            vid_n = stats.get("videos_downloaded", 0)
            vid_txt = f", {vid_n} vidéo(s)" if vid_n else ""
            if self.animate:
                self._erase_block_unlocked()
            if is_cancelled:
                print(
                    f"  {C_ORANGE}‖{C_RESET} {C_BOLD}{cname}{C_RESET} "
                    f"{C_DIM}: mis en pause (reprise prête sur .part){C_RESET}",
                    flush=True,
                )
            elif is_total_fail:
                print(
                    f"  {C_RED}✖{C_RESET} {C_BOLD}{cname}{C_RESET} "
                    f"{C_DIM}: interrompu par une erreur réseau (reprise prête sur .part){C_RESET}",
                    flush=True,
                )
            else:
                print(
                    f"  {C_GREEN}✔{C_RESET}  {C_BOLD}{cname}{C_RESET} "
                    f"{C_DIM}: {stats['downloaded']} nouveaux{vid_txt}, {stats['skipped']} déjà présents ({mb:.2f} Mo){C_RESET}{err_txt}",
                    flush=True,
                )

    def _compute_percent_unlocked(self, done: bool = False, frozen: bool = False) -> float:
        if done:
            self._last_pct = 100.0
            return 100.0
        if frozen:
            return self._last_pct
        partial = 0.0
        if self.unit_label == "vidéos":
            for v in self.active_videos.values():
                if v["total"] > 0:
                    frac = min(0.99, max(0.01, v["done"] / v["total"]))
                else:
                    frac = 0.25
                partial += frac
        else:
            counted_courses = set()
            for v in self.active_videos.values():
                c = v["course"]
                if v["total"] > 0:
                    frac = min(0.99, max(0.01, v["done"] / v["total"]))
                else:
                    frac = 0.25
                if c not in counted_courses:
                    partial += frac
                    counted_courses.add(c)
            rem_active = max(0, len(self.active) - len(counted_courses))
            partial += rem_active * 0.15
        pct = ((self.done + partial) / self.total) * 100.0
        pct = max(0.0, min(99.5, pct))
        if self.done > 0:
            pct = max(self._last_pct, pct)
        if self.active_videos or self.done > 0 or pct > self._last_pct:
            self._last_pct = pct
        return self._last_pct

    def _unit_summary_unlocked(self, done: bool = False, frozen: bool = False) -> str:
        if self.unit_label == "vidéos":
            if not done and not frozen and self.done < self.total:
                return f"Vidéo {min(self.total, self.done + 1)}/{self.total}"
            return f"{self.done}/{self.total} vidéos"
        if self.unit_label == "chapitres":
            if not done and not frozen and self.done < self.total:
                return f"Chapitre {min(self.total, self.done + 1)}/{self.total}"
            return f"{self.done}/{self.total} chapitres"
        return f"{self.done}/{self.total} cours"

    def _build_lines_unlocked(self, done: bool = False, paused: bool = False, failed: bool = False) -> list:
        import shutil
        import avatar_art

        cols = shutil.get_terminal_size((100, 24)).columns
        frozen = paused or failed
        pct = self._compute_percent_unlocked(done=done, frozen=frozen)
        unit_txt = self._unit_summary_unlocked(done=done, frozen=frozen)

        active_vids = list(self.active_videos.values())
        if active_vids and not frozen:
            tot_done_b = sum(v["done"] for v in active_vids)
            tot_all_b = sum(v["total"] for v in active_vids if v["total"] > 0)
            tot_spd = sum(v["speed"] for v in active_vids)
            done_mb = tot_done_b / (1024 * 1024)
            spd_txt = f" | {format_speed(tot_spd)}" if tot_spd > 0 else ""
            if tot_all_b > 0:
                all_mb = tot_all_b / (1024 * 1024)
                summary = f"{unit_txt} | {done_mb:.1f} / {all_mb:.1f} Mo{spd_txt}"
            else:
                summary = f"{unit_txt} | {done_mb:.1f} Mo{spd_txt}"
            v0 = active_vids[0]
            extra_v = f" (+{len(active_vids) - 1})" if len(active_vids) > 1 else ""
            detail = f"En cours : {v0['filename']}{extra_v}"
            metrics = f"{pct:.1f}% {done_mb:.1f}Mo {tot_spd / (1024 * 1024):.1f}Mo/s {v0['filename']} {v0['course']}"
        else:
            mb = self.bytes_total / (1024 * 1024)
            summary = f"{unit_txt} | {self.downloaded} fichiers ({mb:.1f} Mo)"
            cur = next(iter(self.active), "")
            if paused:
                detail = "Mis en pause (fichiers .part conservés)"
            elif failed:
                detail = "Interrompu par une erreur réseau"
            elif done:
                detail = "Terminé"
            else:
                detail = f"En cours : {cur}" if cur else "Préparation..."
            metrics = f"{pct:.1f}% {self.done}/{self.total} {self.downloaded}fichiers {mb:.1f}Mo {cur}"

        return avatar_art.render_cli_avatar_block(
            percent=pct,
            metrics_text=metrics,
            summary_line=summary,
            detail_line=detail,
            term_width=cols,
            tick=self._tick,
            use_color=USE_COLOR,
            done=done,
            paused=paused,
            failed=failed,
        )

    def _loop(self):
        while not self._stop.is_set():
            with self._lock:
                self._tick += 1
                self._draw_block_unlocked(done=False, paused=False, failed=False)
            time.sleep(0.18)


# ------------------------- Client Moodle -------------------------

class SessionExpiredError(RuntimeError):
    """Levée lorsque Moodle redirige vers login/index.php ou refuse la session."""


class DownloadCancelledError(RuntimeError):
    """Levée lorsque l'utilisateur met en pause ou arrête proprement un téléchargement."""


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse les redirections vers HTTP non chiffré ou vers une IP locale/privée (anti-SSRF)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        abs_url = urllib.parse.urljoin(req.full_url, newurl)
        validate_remote_url(abs_url)
        return super().redirect_request(req, fp, code, msg, headers, abs_url)


class _CaptureExternalRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Suit les redirections sur le même hôte Moodle, mais stoppe avant tout hôte externe (zéro fuite de cookie)."""

    def __init__(self, expected_host: str):
        self.expected_host = expected_host
        self.external_location = None

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        abs_url = urllib.parse.urljoin(req.full_url, newurl)
        validate_remote_url(abs_url)
        target_host = urllib.parse.urlparse(abs_url).netloc.lower()
        if target_host != self.expected_host:
            self.external_location = abs_url
            return None
        return super().redirect_request(req, fp, code, msg, headers, abs_url)


class MoodleClient:
    """Client HTTP sécurisé pour Moodle 4 (HTTPS obligatoire, cookie MoodleSession validé)."""

    def __init__(self, base_url: str, session_cookie: str):
        self.base_url = normalize_base_url(base_url)
        self.host = urllib.parse.urlparse(self.base_url).netloc.lower()
        clean_cookie = (session_cookie or "").strip()
        if not SESSION_COOKIE_RE.fullmatch(clean_cookie):
            raise ValueError(
                "Format du cookie MoodleSession invalide (attendu : 8 à 128 caractères alphanumériques, sans espace ni retour à la ligne)."
            )
        self.session_cookie = clean_cookie
        self.ssl_ctx = ssl.create_default_context()
        self.ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self.sesskey = None
        self.site_name = ""
        self._bbb_group_lock = threading.Lock()
        self._active_bbb_group = {}

    def _opener(self):
        op = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=self.ssl_ctx),
            _SafeRedirectHandler(),
        )
        op.addheaders = [
            ("User-Agent", USER_AGENT),
            ("Cookie", f"MoodleSession={self.session_cookie}"),
        ]
        return op

    def _opener_no_cookie(self):
        """Opener HTTPS sécurisé sans cookie MoodleSession (pour les serveurs externes comme classevirtuelle.unchk.sn)."""
        op = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=self.ssl_ctx),
            _SafeRedirectHandler(),
        )
        op.addheaders = [("User-Agent", USER_AGENT)]
        return op

    def fetch_bytes(self, url: str, data: bytes = None, headers: dict = None, retries: int = 3):
        validate_remote_url(url)
        last_err = None
        for attempt in range(retries):
            try:
                req = urllib.request.Request(url, data=data)
                if headers:
                    for k, v in headers.items():
                        req.add_header(k, v)
                with self._opener().open(req, timeout=45) as resp:
                    ct = resp.headers.get("Content-Type", "")
                    cd = resp.headers.get("Content-Disposition", "")
                    chunks = []
                    total = 0
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_DOWNLOAD_BYTES:
                            raise RuntimeError(f"Fichier trop volumineux (> {MAX_DOWNLOAD_BYTES // (1024 * 1024)} Mo)")
                        chunks.append(chunk)
                    return b"".join(chunks), resp.geturl(), ct, cd
            except Exception as err:
                last_err = err
                if attempt + 1 < retries:
                    time.sleep(1.0 * (attempt + 1))
        raise last_err

    def fetch_bytes_external(self, url: str, max_bytes: int = MAX_CHAT_XML_BYTES, retries: int = 3):
        """Télécharge une petite ressource HTTPS externe sans jamais envoyer le cookie MoodleSession."""
        validate_remote_url(url)
        last_err = None
        for attempt in range(retries):
            try:
                req = urllib.request.Request(url)
                with self._opener_no_cookie().open(req, timeout=45) as resp:
                    ct = resp.headers.get("Content-Type", "")
                    cd = resp.headers.get("Content-Disposition", "")
                    chunks = []
                    total = 0
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            raise RuntimeError(f"Ressource externe trop volumineuse (> {max_bytes // (1024 * 1024)} Mo)")
                        chunks.append(chunk)
                    return b"".join(chunks), resp.geturl(), ct, cd
            except Exception as err:
                last_err = err
                if attempt + 1 < retries:
                    time.sleep(1.0 * (attempt + 1))
        raise last_err

    def _probe_external_video(self, url: str) -> bool:
        """Vérifie rapidement si une URL vidéo externe existe sans télécharger le fichier (zéro cookie)."""
        try:
            validate_remote_url(url)
            req = urllib.request.Request(url, headers={"Range": "bytes=0-0"})
            with self._opener_no_cookie().open(req, timeout=12) as resp:
                status = getattr(resp, "status", 200)
                ct = (resp.headers.get("Content-Type") or "").lower()
                return status in (200, 206) and ("text/html" not in ct)
        except Exception:
            return False

    def resolve_external_redirect(self, moodle_url: str, retries: int = 2) -> str:
        """Suit une URL Moodle (ex: bbb_view.php?action=play) et renvoie l'URL cible externe sans fuite de cookie."""
        validate_remote_url(moodle_url)
        if not same_host(moodle_url, self.host):
            raise ValueError("L'URL de lecture doit appartenir à la plateforme Moodle.")
        parsed_in = urllib.parse.urlparse(moodle_url)
        q_in = urllib.parse.parse_qs(parsed_in.query)
        rtype_lbl = (q_in.get("rtype") or ["?"])[0]
        last_err = None
        for attempt in range(retries):
            handler = _CaptureExternalRedirectHandler(self.host)
            op = urllib.request.build_opener(
                urllib.request.HTTPSHandler(context=self.ssl_ctx),
                handler,
            )
            op.addheaders = [
                ("User-Agent", USER_AGENT),
                ("Cookie", f"MoodleSession={self.session_cookie}"),
            ]
            try:
                with op.open(urllib.request.Request(moodle_url), timeout=30) as resp:
                    if handler.external_location:
                        return handler.external_location
                    status = getattr(resp, "status", 200)
                    final_url = resp.geturl()
                    body = resp.read(262144).decode("utf-8", errors="replace")
                    if "login/index.php" in final_url or "login/index.php" in body[:2500]:
                        raise SessionExpiredError("Session Moodle expirée lors de l'ouverture de l'enregistrement.")

                    # 1. Redirections HTML/JS/iframe ou liens BigBlueButton explicites (vidéo ou présentation)
                    candidates = []
                    for pat in (
                        r'<meta[^>]+http-equiv=["\']?refresh["\']?[^>]+url\s*=\s*["\']?(https://[^"\'\s<>]+)',
                        r'(?:window\.)?location(?:\.href)?\s*=\s*["\'](https://[^"\'\s<>]+)["\']',
                        r'location\.replace\(\s*["\'](https://[^"\'\s<>]+)["\']\s*\)',
                        r'<iframe[^>]+src=["\'](https://[^"\'\s<>]+)["\']',
                        r'(https://[^"\'\s<>]+/(?:playback/(?:presentation|video)|video)/[^"\'\s<>]+)',
                        r'<a[^>]+href=["\'](https://[^"\'\s<>]+(?:classevirtuelle|bigbluebutton|playback|presentation)[^"\'\s<>]*)["\']',
                    ):
                        for m in re.finditer(pat, body, re.I):
                            cand = html_lib.unescape(m.group(1)).strip()
                            if cand and cand not in candidates:
                                candidates.append(cand)
                    for target in candidates:
                        try:
                            validate_remote_url(target)
                        except ValueError:
                            continue
                        if not same_host(target, self.host) or "/playback/" in target.lower() or "/video/" in target.lower():
                            return target

                    # 2. Extraction du message d'alerte Moodle (pour diagnostic clair sans exposer de secret)
                    diag_msg = ""
                    for alert_pat in (
                        r'<div[^>]*class="[^"]*(?:alert-danger|alert-warning|errormessage|notifyproblem)[^"]*"[^>]*>(.*?)</div>',
                        r'<p[^>]*class="[^"]*errormessage[^"]*"[^>]*>(.*?)</p>',
                        r'<title>(.*?)</title>',
                    ):
                        m_al = re.search(alert_pat, body, re.S | re.I)
                        if m_al:
                            txt = re.sub(r"<[^>]+>", " ", html_lib.unescape(m_al.group(1)))
                            txt = re.sub(r"\s+", " ", txt).strip()
                            if txt:
                                diag_msg = txt[:160]
                                break
                    diag_suffix = f", message={diag_msg}" if diag_msg else ""
                    raise RuntimeError(
                        f"Impossible de résoudre l'adresse du lecteur vidéo BigBlueButton "
                        f"(HTTP {status}, rtype={rtype_lbl}{diag_suffix})."
                    )
            except urllib.error.HTTPError as err:
                if handler.external_location:
                    return handler.external_location
                loc = err.headers.get("Location") if err.headers else None
                if err.code in (301, 302, 303, 307, 308) and loc:
                    abs_url = urllib.parse.urljoin(moodle_url, loc)
                    validate_remote_url(abs_url)
                    if "login/index.php" in abs_url:
                        raise SessionExpiredError("Session Moodle expirée.") from err
                    return abs_url
                last_err = err
            except SessionExpiredError:
                raise
            except Exception as err:
                last_err = err
            if attempt + 1 < retries:
                time.sleep(1.0 * (attempt + 1))
        raise last_err

    def fetch_text(self, url: str, data: bytes = None, headers: dict = None, retries: int = 3):
        body, final_url, ct, cd = self.fetch_bytes(url, data=data, headers=headers, retries=retries)
        return body.decode("utf-8", errors="replace"), final_url, ct, cd

    def _call_ajax(self, methodname: str, args: dict, retries: int = 2):
        ajax_url = f"{self.base_url}/lib/ajax/service.php?sesskey={self.sesskey}&info={methodname}"
        payload = json.dumps([{"index": 0, "methodname": methodname, "args": args}]).encode("utf-8")
        resp_text, final_url, _, _ = self.fetch_text(
            ajax_url, data=payload, headers={"Content-Type": "application/json"}, retries=retries
        )
        if "login/index.php" in final_url or "servicerequireslogin" in resp_text or "invalidsesskey" in resp_text:
            raise SessionExpiredError("Session Moodle expirée. Actualise ton cookie MoodleSession.")
        arr = json.loads(resp_text)
        if not arr or arr[0].get("error"):
            exc = arr[0].get("exception", {}) if arr else {}
            errcode = str(exc.get("errorcode", "")).lower()
            if errcode in ("servicerequireslogin", "invalidsesskey", "requireloginerror"):
                raise SessionExpiredError("Session Moodle expirée. Actualise ton cookie MoodleSession.")
            raise RuntimeError(f"Erreur API Moodle ({methodname}) : {arr}")
        return arr[0].get("data")

    def ping_session(self) -> bool:
        """Vérifie et prolonge la session Moodle active (utilisé par le mode veille)."""
        html, final_url, _, _ = self.fetch_text(f"{self.base_url}/my/courses.php", retries=2)
        if "login/index.php" in final_url or "login/index.php" in html[:2500]:
            raise SessionExpiredError(
                "Session Moodle expirée. Reconnecte-toi dans ton navigateur et mets à jour MoodleSession."
            )
        m_sess = re.search(r'"sesskey":"([^"]+)"', html) or re.search(r'sesskey=([A-Za-z0-9]+)', html)
        if m_sess:
            self.sesskey = m_sess.group(1)
        return True

    def connect_and_list_courses(self):
        """Vérifie la session et renvoie la liste des cours inscrits (enrichis avec semestre et statut en cours)."""
        html, final_url, _, _ = self.fetch_text(f"{self.base_url}/my/courses.php", retries=2)
        if "login/index.php" in final_url or "login/index.php" in html[:2500]:
            raise SessionExpiredError(
                "Session invalide ou expirée (redirection vers la page de connexion). "
                "Vérifie que tu es connecté sur ta plateforme Moodle et recopie le cookie MoodleSession."
            )

        m_sess = re.search(r'"sesskey":"([^"]+)"', html) or re.search(
            r'sesskey=([A-Za-z0-9]+)', html
        )
        if not m_sess:
            raise RuntimeError("Impossible de trouver la clé de session Moodle (sesskey).")
        self.sesskey = m_sess.group(1)
        self.site_name = extract_moodle_site_name(html)

        data_all = self._call_ajax(
            "core_course_get_enrolled_courses_by_timeline_classification",
            {
                "offset": 0,
                "limit": 200,
                "classification": "all",
                "sort": "fullname",
                "customfieldname": "",
                "customfieldvalue": "",
            },
        )
        courses = data_all.get("courses", []) if isinstance(data_all, dict) else []

        inprogress_ids = set()
        try:
            data_ip = self._call_ajax(
                "core_course_get_enrolled_courses_by_timeline_classification",
                {
                    "offset": 0,
                    "limit": 200,
                    "classification": "inprogress",
                    "sort": "fullname",
                    "customfieldname": "",
                    "customfieldvalue": "",
                },
                retries=1,
            )
            if isinstance(data_ip, dict):
                inprogress_ids = {c["id"] for c in data_ip.get("courses", []) if "id" in c}
        except Exception:
            pass

        for c in courses:
            c["_inprogress"] = c.get("id") in inprogress_ids
            c["_semester"] = detect_course_semester(c)
            c["_level"] = detect_course_level(c)

        # Propagation par UE : si un cours de la même UE a un semestre/niveau détecté, ses voisins en héritent
        ue_sem = {}
        ue_lvl = {}
        for c in courses:
            ue_k = (c.get("coursecategory") or "").strip().lower()
            if not ue_k:
                continue
            if c["_semester"] and ue_k not in ue_sem:
                ue_sem[ue_k] = c["_semester"]
            if c["_level"] and ue_k not in ue_lvl:
                ue_lvl[ue_k] = c["_level"]
        for c in courses:
            ue_k = (c.get("coursecategory") or "").strip().lower()
            if not c["_semester"] and ue_k in ue_sem:
                c["_semester"] = ue_sem[ue_k]
            if not c["_level"] and ue_k in ue_lvl:
                c["_level"] = ue_lvl[ue_k]
        return courses

    def get_course_state(self, course_id: int):
        """Récupère les sections et modules d'un cours via core_courseformat_get_state."""
        raw_state = self._call_ajax("core_courseformat_get_state", {"courseid": int(course_id)})
        state = json.loads(raw_state) if isinstance(raw_state, str) else raw_state
        cms = {str(cm["id"]): cm for cm in state.get("cm", [])}
        sections = []
        for sec in state.get("section", []):
            sec_cms = []
            for cmid in sec.get("cmlist", []):
                cm = cms.get(str(cmid))
                if cm:
                    sec_cms.append(
                        {
                            "id": cm.get("id"),
                            "name": cm.get("name", ""),
                            "module": cm.get("module", ""),
                            "url": cm.get("url"),
                            "visible": cm.get("visible", True),
                        }
                    )
            sections.append(
                {
                    "id": sec.get("id"),
                    "number": sec.get("number", 0),
                    "title": sec.get("title", ""),
                    "cms": sec_cms,
                }
            )
        return sections

    @staticmethod
    def _with_query_param(url: str, key: str, value: str) -> str:
        parts = urllib.parse.urlsplit(url)
        pairs = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if k != key]
        pairs.append((key, value))
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(pairs), parts.fragment))

    def activate_bbb_group(self, room_url: str, group_id: int) -> None:
        """Bascule le groupe actif de la session Moodle ($SESSION->activegroup) avant de lire un enregistrement."""
        gid = int(group_id or 0)
        if not room_url or gid <= 0 or not same_host(room_url, self.host):
            return
        switch_url = self._with_query_param(room_url, "group", str(gid))
        html, final_url, _, _ = self.fetch_text(switch_url, retries=2)
        if "login/index.php" in final_url or "login/index.php" in html[:2500]:
            raise SessionExpiredError("Session Moodle expirée lors du changement de groupe BigBlueButton.")
        self._active_bbb_group[room_url] = gid

    def get_bbb_recordings(self, bbb_cm_url: str) -> list:
        """Liste tous les enregistrements BigBlueButton d'une salle (en parcourant tous les groupes séparés : CM, GRP-x...)."""
        clean_url = (bbb_cm_url or "").replace("&amp;", "&")
        if not clean_url or not same_host(clean_url, self.host):
            return []
        html, final_url, _, _ = self.fetch_text(clean_url, retries=2)
        if "login/index.php" in final_url or "login/index.php" in html[:2500]:
            raise SessionExpiredError("Session Moodle expirée lors de la lecture d'une salle BigBlueButton.")

        m_bbb = re.search(r'data-bbbid="(\d+)"', html) or re.search(r'data-bbb-id="(\d+)"', html)
        bbbid = int(m_bbb.group(1)) if m_bbb else None
        m_tools = re.search(r'data-tools="([^"]*)"', html)
        tools = html_lib.unescape(m_tools.group(1)) if m_tools else "protect,unprotect,publish,unpublish,delete"

        # Détecte les groupes séparés (ex: CM, GRP-3) dans le sélecteur Moodle
        groups = []
        m_sel = re.search(r'<select[^>]+name="group"[^>]*>(.*?)</select>', html, re.S | re.I)
        if m_sel:
            for gid_s, glabel in re.findall(r'<option[^>]+value="(\d+)"[^>]*>(.*?)</option>', m_sel.group(1), re.S | re.I):
                gid = int(gid_s)
                lbl = re.sub(r"<[^>]+>", "", html_lib.unescape(glabel)).strip()
                if gid > 0:
                    groups.append((gid, lbl))
        if not groups:
            m_gid = re.search(r'data-group-id="(\d+)"', html)
            gid = int(m_gid.group(1)) if m_gid else 0
            groups = [(gid, "")]

        recordings = []
        seen_keys = set()

        def _extract_rows_from_tabledata(tabledata, group_label: str, group_id: int = 0):
            raw_rows = tabledata.get("data", []) if isinstance(tabledata, dict) else []
            if isinstance(raw_rows, str):
                try:
                    raw_rows = json.loads(raw_rows)
                except Exception:
                    raw_rows = []
            if not isinstance(raw_rows, list):
                return
            for row in raw_rows:
                if not isinstance(row, dict):
                    continue
                pb_html = str(row.get("playback") or "")
                raw_links = re.findall(r'href="([^"]+bbb_view\.php\?[^"]*action=play[^"]*)"', pb_html, re.I)
                all_links = []
                for lk in raw_links:
                    ul = html_lib.unescape(lk)
                    if same_host(ul, self.host) and ul not in all_links:
                        all_links.append(ul)
                if not all_links:
                    continue
                play_url = next((lk for lk in all_links if "rtype=video" in lk.lower()), all_links[0])
                alt_play_urls = [lk for lk in all_links if lk != play_url]
                m_rid = re.search(r'data-recordingid="(\d+)"', pb_html) or re.search(r"[?&]rid=(\d+)", play_url)
                rid = m_rid.group(1) if m_rid else play_url
                key = f"{rid}:{group_label}"
                if key in seen_keys:
                    continue
                seen_keys.add(key)

                rec_name = re.sub(r"<[^>]+>", "", html_lib.unescape(str(row.get("recording") or ""))).strip()
                date_iso, ts = parse_bbb_date(row.get("date"))
                dur_m = re.search(r"\d+", str(row.get("duration") or ""))
                duration_min = int(dur_m.group(0)) if dur_m else 0
                recordings.append(
                    {
                        "rid": str(rid),
                        "name": rec_name,
                        "group": group_label,
                        "group_id": int(group_id or 0),
                        "room_url": clean_url,
                        "date_iso": date_iso,
                        "timestamp": ts,
                        "duration_min": duration_min,
                        "play_url": play_url,
                        "alt_play_urls": alt_play_urls,
                    }
                )

        if bbbid is not None:
            for gid, glabel in groups:
                args = {"bigbluebuttonbnid": bbbid, "tools": tools}
                if gid > 0:
                    args["groupid"] = gid
                try:
                    data = self._call_ajax("mod_bigbluebuttonbn_get_recordings", args, retries=2)
                    if isinstance(data, dict) and data.get("tabledata"):
                        _extract_rows_from_tabledata(data["tabledata"], glabel, group_id=gid)
                except SessionExpiredError:
                    raise
                except Exception:
                    continue

        # Fallback si le tableau est déjà rendu en HTML (sans AJAX)
        if not recordings:
            for m_link in re.finditer(
                r'href="([^"]+bbb_view\.php\?[^"]*action=play[^"]*)"', html, re.I
            ):
                play_url = html_lib.unescape(m_link.group(1))
                if not same_host(play_url, self.host):
                    continue
                m_rid = re.search(r"[?&]rid=(\d+)", play_url)
                rid = m_rid.group(1) if m_rid else play_url
                if rid in seen_keys:
                    continue
                seen_keys.add(rid)
                recordings.append(
                    {
                        "rid": str(rid),
                        "name": "",
                        "group": groups[0][1] if groups else "",
                        "group_id": int(groups[0][0]) if groups else 0,
                        "room_url": clean_url,
                        "date_iso": "",
                        "timestamp": 0,
                        "duration_min": 0,
                        "play_url": play_url,
                        "alt_play_urls": [],
                    }
                )

        recordings.sort(key=lambda r: (r["timestamp"], r["rid"]), reverse=True)
        return recordings

    def resolve_bbb_video(
        self,
        play_url: str,
        room_url: str = "",
        group_id: int = 0,
        alt_play_urls: list = None,
    ) -> dict:
        """Résout un lien bbb_view.php?action=play vers l'URL MP4/WebM directe (bascule le groupe Moodle si besoin)."""
        gid = int(group_id or 0)
        cand_urls = [play_url]
        for alt in (alt_play_urls or []):
            if alt and alt not in cand_urls:
                cand_urls.append(alt)

        playback_url = None
        first_err = None
        with self._bbb_group_lock:
            if room_url and gid > 0 and self._active_bbb_group.get(room_url) != gid:
                try:
                    self.activate_bbb_group(room_url, gid)
                except SessionExpiredError:
                    raise
                except Exception:
                    pass

            for idx, cand_u in enumerate(cand_urls):
                try:
                    playback_url = self.resolve_external_redirect(cand_u)
                    break
                except SessionExpiredError:
                    raise
                except Exception as err:
                    if first_err is None:
                        first_err = err
                    # Si Moodle a perdu/ignoré le groupe actif de session, force la bascule puis réessaie
                    if room_url and gid > 0 and idx == 0:
                        try:
                            self.activate_bbb_group(room_url, gid)
                            try:
                                playback_url = self.resolve_external_redirect(cand_u)
                            except SessionExpiredError:
                                raise
                            except Exception:
                                playback_url = self.resolve_external_redirect(
                                    self._with_query_param(cand_u, "group", str(gid))
                                )
                            break
                        except SessionExpiredError:
                            raise
                        except Exception:
                            pass
        if not playback_url:
            raise first_err or RuntimeError("Impossible de résoudre l'adresse du lecteur vidéo BigBlueButton.")
        parsed_pb = urllib.parse.urlparse(playback_url)

        # Cas 0 : redirection directe vers un fichier vidéo MP4/WebM
        direct_ext = os.path.splitext(parsed_pb.path)[1].lower()
        if direct_ext in (".mp4", ".m4v", ".webm"):
            validate_remote_url(playback_url)
            slug_parts = [p for p in parsed_pb.path.split("/") if p]
            return {
                "playback_url": playback_url,
                "video_url": playback_url,
                "chat_xml_url": "",
                "ext": direct_ext,
                "page_title": "",
                "slug": slug_parts[-2] if len(slug_parts) >= 2 else "",
            }

        page_bytes, final_page_url, ct, _ = self.fetch_bytes_external(playback_url, max_bytes=5 * 1024 * 1024)
        page_html = page_bytes.decode("utf-8", errors="replace")
        parsed_final = urllib.parse.urlparse(final_page_url)

        # Cas 1 : balise <source src="..."> ou <video src="..."> (guillemets doubles ou simples)
        sources = re.findall(
            r'<(?:source|video)\b[^>]*\bsrc=["\']([^"\']+\.(?:mp4|m4v|webm)(?:\?[^"\']*)?)["\']',
            page_html,
            re.I,
        )
        video_url = ""
        chat_xml_url = urllib.parse.urljoin(final_page_url, "video.xml")
        if sources:
            video_src = next(
                (s for s in sources if re.search(r"\.(?:mp4|m4v)(?:\?|$)", s, re.I)),
                sources[0],
            )
            video_url = urllib.parse.urljoin(final_page_url, html_lib.unescape(video_src))
        else:
            # Cas 2 : format Présentation BigBlueButton (?meetingId=<id> ou /playback/presentation/2.3/<id>)
            meeting_id = ""
            q_pb = urllib.parse.parse_qs(parsed_final.query)
            cand_mid = (q_pb.get("meetingId") or [""])[0].strip()
            if re.fullmatch(r"[A-Za-z0-9_-]{8,128}", cand_mid):
                meeting_id = cand_mid
            else:
                m_pres = re.search(r"/playback/presentation/[^/]+/([A-Za-z0-9_-]{8,128})(?:/|$)", parsed_final.path)
                if m_pres:
                    meeting_id = m_pres.group(1)
            if meeting_id:
                origin = f"{parsed_final.scheme}://{parsed_final.netloc}"
                pres_candidates = (
                    f"{origin}/presentation/{meeting_id}/deskshare/deskshare.mp4",
                    f"{origin}/presentation/{meeting_id}/deskshare/deskshare.webm",
                    f"{origin}/presentation/{meeting_id}/video/webcams.mp4",
                    f"{origin}/presentation/{meeting_id}/video/webcams.webm",
                )
                for cand_url in pres_candidates:
                    if self._probe_external_video(cand_url):
                        video_url = cand_url
                        break
                if not video_url:
                    video_url = pres_candidates[2]
                chat_xml_url = f"{origin}/presentation/{meeting_id}/slides_new.xml"
            else:
                video_url = urllib.parse.urljoin(final_page_url, "video-0.mp4")

        validate_remote_url(video_url)
        if chat_xml_url:
            validate_remote_url(chat_xml_url)

        m_title = re.search(r"<h1[^>]*>(.*?)</h1>", page_html, re.S | re.I)
        page_title = re.sub(r"<[^>]+>", "", html_lib.unescape(m_title.group(1))).strip() if m_title else ""

        parsed_vid = urllib.parse.urlparse(video_url)
        ext = os.path.splitext(parsed_vid.path)[1].lower()
        if ext not in (".mp4", ".m4v", ".webm"):
            ext = ".mp4"

        slug_parts = [p for p in parsed_final.path.split("/") if p]
        slug = slug_parts[-1] if slug_parts else ""

        return {
            "playback_url": final_page_url,
            "video_url": video_url,
            "chat_xml_url": chat_xml_url,
            "ext": ext,
            "page_title": page_title,
            "slug": slug,
        }

    def stream_download_external(
        self,
        url: str,
        dest_dir: Path,
        filename: str,
        on_progress=None,
        cancel_event=None,
        retries: int = 4,
    ) -> tuple:
        """Télécharge une vidéo en flux direct vers disque (.part -> renommage atomique) avec reprise HTTP Range."""
        validate_remote_url(url)
        dest_resolved = dest_dir.resolve()
        dest_resolved.mkdir(parents=True, exist_ok=True)
        final_path = fit_path_length(dest_resolved, filename).resolve()
        try:
            final_path.relative_to(dest_resolved)
        except ValueError as err:
            raise RuntimeError(f"Chemin de sortie hors du dossier autorisé : {filename}") from err

        part_path = final_path.with_name(final_path.name + ".part")
        last_err = None

        for attempt in range(retries):
            if cancel_event and cancel_event.is_set():
                raise RuntimeError("Téléchargement interrompu.")
            try:
                existing = part_path.stat().st_size if part_path.exists() else 0
                if existing > MAX_VIDEO_BYTES:
                    part_path.unlink(missing_ok=True)
                    existing = 0

                req = urllib.request.Request(url)
                if existing > 0:
                    req.add_header("Range", f"bytes={existing}-")

                with self._opener_no_cookie().open(req, timeout=60) as resp:
                    status = getattr(resp, "status", 200)
                    ct = (resp.headers.get("Content-Type") or "").lower()
                    if "text/html" in ct:
                        raise RuntimeError("Le serveur a renvoyé une page HTML au lieu d'un flux vidéo.")

                    cl_hdr = resp.headers.get("Content-Length")
                    cr_hdr = resp.headers.get("Content-Range") or ""
                    total_bytes = 0

                    if status == 206 and existing > 0:
                        mode = "ab"
                        written = existing
                        m_cr = re.search(r"/(\d+)\s*$", cr_hdr)
                        if m_cr:
                            total_bytes = int(m_cr.group(1))
                        elif cl_hdr and cl_hdr.isdigit():
                            total_bytes = existing + int(cl_hdr)
                    else:
                        mode = "wb"
                        written = 0
                        if cl_hdr and cl_hdr.isdigit():
                            total_bytes = int(cl_hdr)

                    if total_bytes and total_bytes > MAX_VIDEO_BYTES:
                        raise RuntimeError(
                            f"Vidéo trop volumineuse ({total_bytes / (1024**3):.2f} Go > limite 4 Go)."
                        )

                    t_start = time.monotonic()
                    session_bytes = 0
                    last_cb = 0.0
                    samples = [(t_start, 0)]  # Fenêtre glissante ~4s pour débit instantané réel
                    with open(part_path, mode) as fh:
                        while True:
                            if cancel_event and cancel_event.is_set():
                                raise DownloadCancelledError("Téléchargement mis en pause par l'utilisateur.")
                            chunk = resp.read(VIDEO_CHUNK_BYTES)
                            if not chunk:
                                break
                            written += len(chunk)
                            session_bytes += len(chunk)
                            if written > MAX_VIDEO_BYTES:
                                raise RuntimeError("Taille maximale de vidéo dépassée (4 Go).")
                            fh.write(chunk)
                            now = time.monotonic()
                            if on_progress and (now - last_cb >= 0.35 or (total_bytes and written >= total_bytes)):
                                samples.append((now, session_bytes))
                                while len(samples) > 2 and (now - samples[0][0]) > 4.0:
                                    samples.pop(0)
                                dt = max(0.05, now - samples[0][0])
                                db = session_bytes - samples[0][1]
                                inst_speed = db / dt if db > 0 else (session_bytes / max(0.05, now - t_start))
                                on_progress(written, total_bytes, inst_speed)
                                last_cb = now

                    if total_bytes and written < total_bytes:
                        raise RuntimeError(f"Téléchargement incomplet ({written}/{total_bytes} octets).")

                    os.replace(part_path, final_path)
                    if on_progress:
                        on_progress(written, total_bytes or written, 0.0)
                    return final_path, written

            except urllib.error.HTTPError as err:
                if err.code == 416 and part_path.exists():
                    # Plage déjà atteinte ou décalée : on repart proprement
                    part_path.unlink(missing_ok=True)
                    last_err = err
                    continue
                last_err = err
            except Exception as err:
                if cancel_event and cancel_event.is_set():
                    raise
                last_err = err

            if attempt + 1 < retries:
                time.sleep(2.0 * (attempt + 1))

        raise last_err


# ------------------------- Utilitaires noms & chemins -------------------------

def _check_public_host(hostname: str):
    """Bloque les hôtes locaux, privés ou réservés (protection anti-SSRF)."""
    low = (hostname or "").strip().lower().rstrip(".")
    if not low or low in ("localhost", "localhost.localdomain") or low.endswith(".local"):
        raise ValueError("Adresse locale interdite pour la plateforme Moodle.")
    try:
        ip = ipaddress.ip_address(low)
        if not ip.is_global:
            raise ValueError("Adresse IP privée ou réservée interdite.")
        return
    except ValueError as err:
        if "interdite" in str(err):
            raise
    # Vérifie si le nom d'hôte résout vers une IP privée/loopback (lorsque DNS disponible)
    try:
        infos = socket.getaddrinfo(low, 443, type=socket.SOCK_STREAM)
        for info in infos:
            addr = ipaddress.ip_address(info[4][0])
            if not addr.is_global:
                raise ValueError(f"L'hôte {low} pointe vers une IP privée/locale interdite.")
    except socket.gaierror:
        pass


def validate_remote_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() != "https":
        raise ValueError("Seul le protocole HTTPS est autorisé.")
    if not parsed.hostname or parsed.username or parsed.password:
        raise ValueError(f"URL invalide : {url}")
    _check_public_host(parsed.hostname)
    return url


def normalize_base_url(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("URL vide.")
    if re.match(r"^http://", raw, re.I):
        raise ValueError("HTTP non chiffré refusé. Utilise une adresse en HTTPS.")
    if not re.match(r"^https://", raw, re.I):
        raw = "https://" + raw
    parsed = urllib.parse.urlparse(raw)
    if not parsed.hostname or parsed.username or parsed.password:
        raise ValueError(f"URL invalide : {raw}")
    _check_public_host(parsed.hostname)
    port_part = f":{parsed.port}" if parsed.port and parsed.port != 443 else ""
    return f"https://{parsed.hostname.lower()}{port_part}"


_PS_FOLDER_PICKER = (
    "Add-Type -AssemblyName System.Windows.Forms; "
    "$f = New-Object System.Windows.Forms.FolderBrowserDialog; "
    "$f.Description = 'Choisis le dossier ou ranger tes cours UN-CHK'; "
    "$f.ShowNewFolderButton = $true; "
    "if ($f.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $f.SelectedPath }"
)


def pick_folder_in_os(initial_dir: str = "") -> str:
    """Ouvre le sélecteur de dossier natif (Windows, macOS, Linux, WSL) sans dépendance externe."""
    is_wsl = (not sys.platform.startswith("win")) and (
        sys.platform != "darwin" and "microsoft" in os.uname().release.lower()
    )

    if is_wsl:
        res = subprocess.run(
            ["powershell.exe", "-NoProfile", "-STA", "-Command", _PS_FOLDER_PICKER],
            capture_output=True,
            text=True,
            timeout=120,
        )
        win_path = (res.stdout or "").strip()
        if not win_path:
            return ""
        conv = subprocess.check_output(["wslpath", "-u", win_path], text=True, timeout=10).strip()
        return conv

    if sys.platform == "darwin":
        try:
            res = subprocess.run(
                ["osascript", "-e", 'POSIX path of (choose folder with prompt "Choisis le dossier de tes cours UN-CHK")'],
                capture_output=True,
                text=True,
                timeout=120,
            )
            return (res.stdout or "").strip()
        except Exception:
            pass

    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        kwargs = {"title": "Choisis le dossier où ranger tes cours UN-CHK"}
        if initial_dir and Path(initial_dir).is_dir():
            kwargs["initialdir"] = initial_dir
        chosen = filedialog.askdirectory(**kwargs)
        root.destroy()
        return str(chosen or "").strip()
    except Exception:
        pass

    if sys.platform.startswith("win"):
        res = subprocess.run(
            ["powershell.exe", "-NoProfile", "-STA", "-Command", _PS_FOLDER_PICKER],
            capture_output=True,
            text=True,
            timeout=120,
        )
        return (res.stdout or "").strip()

    for cmd in (
        ["zenity", "--file-selection", "--directory", "--title=Choisis le dossier des cours UN-CHK"],
        ["kdialog", "--getexistingdirectory", initial_dir or str(Path.home())],
    ):
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip()
            return ""
        except FileNotFoundError:
            continue

    raise RuntimeError("Aucun sélecteur graphique disponible sur ce système. Saisis le chemin directement.")


def open_folder_in_os(path: Path) -> None:
    """Ouvre un dossier dans l'explorateur du système (Windows, WSL, macOS, Linux)."""
    target = Path(path).resolve()
    target.mkdir(parents=True, exist_ok=True)
    if sys.platform.startswith("win"):
        os.startfile(str(target))
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        is_wsl = "microsoft" in os.uname().release.lower()
        if is_wsl:
            try:
                win_p = subprocess.check_output(["wslpath", "-w", str(target)], text=True, timeout=5).strip()
                subprocess.Popen(["explorer.exe", win_p])
                return
            except Exception:
                pass
        subprocess.Popen(["xdg-open", str(target)])


def validate_output_dir(raw_path: str) -> Path:
    """Valide le dossier de destination (nettoie guillemets Windows/PowerShell, interdit UNC et caractères nuls)."""
    clean = (raw_path or "").strip()
    # Retire un éventuel '& ' issu d'un glisser-déposer PowerShell
    if clean.startswith("& "):
        clean = clean[2:].strip()
    # Retire les guillemets entourant le chemin (« Copier en tant que chemin » sous Windows)
    while len(clean) >= 2 and clean[0] == clean[-1] and clean[0] in ('"', "'"):
        clean = clean[1:-1].strip()
    if not clean or "\x00" in clean or '"' in clean:
        raise ValueError("Chemin de destination invalide.")
    if clean.startswith("\\\\") or clean.startswith("//"):
        raise ValueError("Les chemins réseau UNC sont interdits.")
    return Path(clean).expanduser().resolve()


def _fold_text(text: str) -> str:
    """Normalise un nom (sans accents, minuscules, espaces simples) pour comparer des dossiers existants."""
    norm = unicodedata.normalize("NFKD", html_lib.unescape(text or ""))
    ascii_only = "".join(ch for ch in norm if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9]+", " ", ascii_only.lower()).strip()
    return cleaned


def _fold_compact(text: str) -> str:
    return _fold_text(text).replace(" ", "")


def _match_existing_subdir(parent: Path, target_name: str):
    """Retrouve un sous-dossier existant équivalent (sans accents/casse) sans jamais confondre 1 et 2."""
    if not parent or not parent.is_dir():
        return None
    t_fold = _fold_text(target_name)
    t_compact = t_fold.replace(" ", "")
    if not t_compact:
        return None
    t_nums = re.findall(r"\d+", t_fold)
    t_tokens = {tok for tok in t_fold.split() if len(tok) >= 3}

    try:
        subdirs = [d for d in parent.iterdir() if d.is_dir() and not d.name.startswith(".")]
    except OSError:
        return None

    # 1. Correspondance exacte normalisée (accents/ponctuation/espaces ignorés)
    for d in subdirs:
        if _fold_compact(d.name) == t_compact:
            return d

    # 2. Correspondance souple sécurisée (les numéros présents dans les deux noms doivent concorder)
    best_dir = None
    best_score = 0.0
    for d in subdirs:
        d_fold = _fold_text(d.name)
        d_compact = d_fold.replace(" ", "")
        if not d_compact:
            continue
        d_nums = re.findall(r"\d+", d_fold)
        if t_nums and d_nums and t_nums != d_nums:
            continue
        if len(d_compact) >= 8 and len(t_compact) >= 8 and (d_compact in t_compact or t_compact in d_compact):
            score = min(len(d_compact), len(t_compact)) / max(len(d_compact), len(t_compact))
            if score > best_score:
                best_score = score
                best_dir = d
            continue
        d_tokens = {tok for tok in d_fold.split() if len(tok) >= 3}
        if t_tokens and d_tokens:
            inter = len(t_tokens & d_tokens)
            union = len(t_tokens | d_tokens)
            jacc = inter / union
            if jacc >= 0.75 and jacc > best_score:
                best_score = jacc
                best_dir = d

    return best_dir


def resolve_course_dir(course: dict, out_root: Path) -> Path:
    """Retrouve le dossier existant d'un cours (UE/Matière ou Matière directe) ou construit le chemin standard."""
    cid = course.get("id", 0)
    ue_raw = html_lib.unescape(course.get("coursecategory") or "Autres_Cours")
    cname_raw = html_lib.unescape(course.get("fullname") or f"Cours_{cid}")
    ue_folder = sanitize_name(ue_raw, max_len=55)
    course_folder = sanitize_name(cname_raw, max_len=60)

    exact = out_root / ue_folder / course_folder
    if exact.is_dir():
        return exact

    if out_root.is_dir():
        matched_ue = _match_existing_subdir(out_root, ue_raw) or _match_existing_subdir(out_root, ue_folder)
        if matched_ue is not None:
            matched_course = _match_existing_subdir(matched_ue, cname_raw) or _match_existing_subdir(matched_ue, course_folder)
            if matched_course is not None:
                return matched_course
            return matched_ue / course_folder
        direct_course = _match_existing_subdir(out_root, cname_raw) or _match_existing_subdir(out_root, course_folder)
        if direct_course is not None:
            return direct_course

    return exact


def fix_mojibake(text: str) -> str:
    """Corrige les chaînes UTF-8 décodées par erreur en latin-1 (fréquent dans les headers HTTP)."""
    if any(tok in text for tok in ("Ã", "Â", "â€™", "â€", "Å“")):
        try:
            return text.encode("latin-1").decode("utf-8")
        except Exception:
            pass
    return text


def sanitize_name(name: str, max_len: int = 65, is_file: bool = False) -> str:
    name = fix_mojibake(html_lib.unescape(name or "")).strip()
    name = name.replace(":", " - ").replace("/", " - ").replace("\\", " - ")
    name = re.sub(r'[<>"|?*\x00-\x1f]', " ", name)
    name = re.sub(r"\s+", " ", name).strip().strip(". ")
    if not name or name in (".", ".."):
        name = "Sans_titre"
    if is_file and "." in name:
        stem, ext = os.path.splitext(name)
        stem = stem.strip(". ") or "Sans_titre"
        if stem.upper() in WINDOWS_RESERVED_NAMES:
            stem = f"_{stem}"
        ext = ext[:15]
        if len(stem) + len(ext) > max_len:
            stem = stem[: max(10, max_len - len(ext))].rstrip(". -_")
        return f"{stem}{ext}"
    if name.upper() in WINDOWS_RESERVED_NAMES:
        name = f"_{name}"
    if len(name) > max_len:
        name = name[:max_len].rstrip(". -_")
    return name or "Sans_titre"


def filename_from_headers(url: str, cd: str, fallback_stem: str = "fichier", ct: str = "") -> str:
    fname = None
    if cd:
        m = re.search(r"filename\*=UTF-8''([^;\r\n]+)", cd, re.I)
        if m:
            fname = urllib.parse.unquote(m.group(1)).strip("\"' ")
        else:
            m = re.search(r'filename="?([^";\r\n]+)"?', cd, re.I)
            if m:
                fname = fix_mojibake(urllib.parse.unquote(m.group(1)).strip("\"' "))
    if not fname:
        parsed = urllib.parse.urlparse(url)
        base = os.path.basename(urllib.parse.unquote(parsed.path))
        if base and "." in base and not base.endswith(".php"):
            fname = fix_mojibake(base)
    if not fname:
        ext = mimetypes.guess_extension(ct.split(";")[0].strip()) or ".bin"
        fname = f"{fallback_stem}{ext}"
    return sanitize_name(fname, max_len=75, is_file=True)


def fit_path_length(dest_dir: Path, filename: str, max_total: int = MAX_WIN_PATH) -> Path:
    """Garantit que le chemin complet ne dépasse pas la limite Windows/OneDrive."""
    full = dest_dir / filename
    full_str = str(full.resolve())
    if len(full_str) <= max_total:
        return full
    excess = len(full_str) - (max_total - 5)
    stem, ext = os.path.splitext(filename)
    new_stem_len = max(10, len(stem) - excess)
    short_name = stem[:new_stem_len].rstrip(". -_") + ext
    return dest_dir / short_name


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem, suffix, parent = path.stem, path.suffix, path.parent
    i = 2
    while True:
        cand = parent / f"{stem} ({i}){suffix}"
        if not cand.exists():
            return cand
        i += 1


FRENCH_MONTHS = {
    "janvier": 1, "janv": 1,
    "fevrier": 2, "février": 2, "fevr": 2, "févr": 2,
    "mars": 3,
    "avril": 4, "avr": 4,
    "mai": 5,
    "juin": 6,
    "juillet": 7, "juil": 7,
    "aout": 8, "août": 8,
    "septembre": 9, "sept": 9,
    "octobre": 10, "oct": 10,
    "novembre": 11, "nov": 11,
    "decembre": 12, "décembre": 12, "dec": 12, "déc": 12,
}


def parse_bbb_date(raw_date) -> tuple:
    """Convertit une date BigBlueButton (timestamp ms/s ou texte français) en ('YYYY-MM-DD', timestamp_sec)."""
    if raw_date is None or raw_date == "":
        return "", 0
    if isinstance(raw_date, (int, float)):
        ts = int(raw_date / 1000) if raw_date > 10_000_000_000 else int(raw_date)
        if ts > 0:
            dt = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
            return dt.strftime("%Y-%m-%d"), ts
        return "", 0
    s = re.sub(r"<[^>]+>", "", html_lib.unescape(str(raw_date))).strip()
    if s.isdigit():
        val = int(s)
        ts = int(val / 1000) if val > 10_000_000_000 else val
        if ts > 0:
            dt = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
            return dt.strftime("%Y-%m-%d"), ts
    m_fr = re.search(r"(\d{1,2})\s+([a-zA-Zéèêëàâîïôùûç]+)\.?\s+(\d{4})", s)
    if m_fr:
        day = int(m_fr.group(1))
        month = FRENCH_MONTHS.get(m_fr.group(2).lower())
        year = int(m_fr.group(3))
        if month and 1 <= day <= 31:
            try:
                dt = datetime.datetime(year, month, day, tzinfo=datetime.timezone.utc)
                return dt.strftime("%Y-%m-%d"), int(dt.timestamp())
            except ValueError:
                pass
    m_iso = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m_iso:
        try:
            dt = datetime.datetime(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)), tzinfo=datetime.timezone.utc)
            return dt.strftime("%Y-%m-%d"), int(dt.timestamp())
        except ValueError:
            pass
    return "", 0


def detect_filiere_from_courses(courses: list) -> str:
    """Déduit la vraie filière UN-CHK de l'étudiant depuis les codes officiels de ses cours (ex: LSIMAC1242 -> SIMAC)."""
    valid_ids = {f["id"] for f in UN_CHK_FILIERES if f["id"] != "OTHER"}
    aliases = {
        "DA": "IDA",
        "DAPP": "IDA",
        "INFO": "IDA",
        "SCPO": "SCPO",
        "SP": "SCPO",
        "DROIT": "SJPA",
        "SJP": "SJPA",
        "COM": "CD",
        "COMDIG": "CD",
        "SOC": "SOCIO",
        "SEDU": "SE",
        "EDUC": "SE",
        "LT": "DI",
        "LEGAL": "DI",
    }
    counts = {}
    for c in courses or []:
        sn = html_lib.unescape(str(c.get("shortname") or ""))
        m = re.search(r"(?<![A-Za-z0-9])[LM]([A-Z]{2,8})[\s_-]?[1-3][1-6]\d{2}(?![0-9])", sn, re.I)
        if not m:
            continue
        code = m.group(1).upper()
        fid = code if code in valid_ids else aliases.get(code, "")
        if fid in valid_ids:
            counts[fid] = counts.get(fid, 0) + 1
    if not counts:
        return ""
    return max(counts, key=counts.get)


def _parse_unchk_course_code(shortname: str) -> tuple:
    """Décode les codes officiels UN-CHK dans shortname (ex: LSIMAC1242 -> ('L1', 'S2'), LIDA2311 -> ('L2', 'S3'))."""
    m = re.search(r"(?<![A-Za-z0-9])([LM])[A-Z]{2,8}[\s_-]?([1-3])([1-6])\d{2}(?![0-9])", shortname or "", re.I)
    if not m:
        return "", ""
    deg = m.group(1).upper()
    lvl_d = int(m.group(2))
    sem_d = int(m.group(3))
    valid_sems = {
        ("L", 1): (1, 2),
        ("L", 2): (3, 4),
        ("L", 3): (5, 6),
        ("M", 1): (1, 2),
        ("M", 2): (3, 4),
    }
    if sem_d not in valid_sems.get((deg, lvl_d), ()):
        return "", ""
    return f"{deg}{lvl_d}", f"S{sem_d}"


def detect_course_semester(course: dict) -> str:
    """Détecte le semestre d'un cours UN-CHK (ex: S1, S2, S3...) depuis code UN-CHK, shortname, fullname ou UE."""
    _, sem = _parse_unchk_course_code(html_lib.unescape(str(course.get("shortname") or "")))
    if sem:
        return sem
    haystack = " ".join(
        html_lib.unescape(str(course.get(k) or ""))
        for k in ("shortname", "fullname", "coursecategory")
    )
    # Motifs explicites UN-CHK : P13L1S2, L1_S2, L1-S2, M1S1, S2, Semestre 2 (tolère '_' comme séparateur)
    m = re.search(r"(?:L[1-3]|M[1-2])[\s_-]*(S[1-6])(?![A-Za-z0-9])", haystack, re.I)
    if m:
        return m.group(1).upper()
    m = re.search(r"(?<![A-Za-z0-9])Semestre[\s_-]*([1-6])(?![A-Za-z0-9])", haystack, re.I)
    if m:
        return f"S{m.group(1)}"
    m = re.search(r"(?<![A-Za-z0-9])(S[1-6])(?![A-Za-z0-9])", haystack, re.I)
    if m:
        return m.group(1).upper()
    return ""


def detect_course_level(course: dict) -> str:
    """Détecte le niveau d'un cours UN-CHK (L1, L2, L3, M1, M2) depuis code UN-CHK, shortname, fullname ou UE."""
    lvl, _ = _parse_unchk_course_code(html_lib.unescape(str(course.get("shortname") or "")))
    if lvl:
        return lvl
    haystack = " ".join(
        html_lib.unescape(str(course.get(k) or ""))
        for k in ("shortname", "fullname", "coursecategory")
    )
    m = re.search(r"(?<![A-Za-z0-9])Licence[\s_-]*([1-3])(?![A-Za-z0-9])", haystack, re.I)
    if m:
        return f"L{m.group(1)}"
    m = re.search(r"(?<![A-Za-z0-9])Master[\s_-]*([1-2])(?![A-Za-z0-9])", haystack, re.I)
    if m:
        return f"M{m.group(1)}"
    m = re.search(r"(?:P\d{1,2}|[^A-Za-z0-9]|^)(L[1-3]|M[1-2])(?:[\s_-]*S[1-6]|(?![A-Za-z0-9]))", haystack, re.I)
    if m:
        return m.group(1).upper()
    sem = detect_course_semester(course)
    if sem in ("S3", "S4"):
        return "L2"
    if sem in ("S5", "S6"):
        return "L3"
    return ""


def list_available_levels(courses: list) -> list:
    """Renvoie les niveaux distincts détectés dans l'ordre académique (L1..M2)."""
    order = ["L1", "L2", "L3", "M1", "M2"]
    present = {c.get("_level", "") for c in courses if c.get("_level")}
    return [lvl for lvl in order if lvl in present]


def list_available_semesters(courses: list) -> list:
    """Renvoie les semestres distincts détectés triés (ex: ['S1', 'S2'])."""
    sems = sorted({c.get("_semester", "") for c in courses if c.get("_semester")})
    return sems


def filter_courses_by_semester(courses: list, semester_expr: str) -> list:
    """Filtre les cours par semestre : 'all', 'current' (semestre en cours), ou 'S1'/'S2'..."""
    expr = (semester_expr or "all").strip().lower()
    if expr in ("", "all", "tous", "tout"):
        return list(courses)
    if expr in ("current", "actuel", "encours", "en-cours"):
        inprog = [c for c in courses if c.get("_inprogress")]
        pool = inprog if inprog else list(courses)
        sems = list_available_semesters(pool)
        if sems:
            latest = sems[-1]
            matched = [c for c in pool if c.get("_semester") == latest]
            if matched:
                return matched
        return pool
    target = expr.upper()
    if target.isdigit():
        target = f"S{target}"
    return [c for c in courses if (c.get("_semester") or "").upper() == target]


def _format_hms(seconds_float: float) -> str:
    sec = max(0, int(seconds_float))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def parse_bbb_chat_xml(xml_bytes: bytes, title: str) -> str:
    """Convertit video.xml (format popcorn.chattimeline BBB) en transcription Markdown sûre (anti-XXE)."""
    if not xml_bytes or len(xml_bytes) > MAX_CHAT_XML_BYTES:
        return ""
    raw_text = xml_bytes.decode("utf-8", errors="replace")
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", raw_text, re.I):
        raise ValueError("Déclaration XML externe interdite dans video.xml.")
    try:
        root = ET.fromstring(raw_text)
    except ET.ParseError:
        return ""

    entries = []
    for elem in root.iter():
        tag = elem.tag.split("}")[-1].lower()
        if tag != "chattimeline":
            continue
        msg = (elem.attrib.get("message") or elem.text or "").strip()
        if not msg:
            continue
        sender = (elem.attrib.get("name") or "Participant").strip()
        t_raw = elem.attrib.get("in") or "0"
        try:
            t_sec = float(t_raw)
        except ValueError:
            t_sec = 0.0
        entries.append((t_sec, sender, msg))

    if not entries:
        return ""
    entries.sort(key=lambda item: item[0])
    lines = [f"# Chat de la session : {title}", ""]
    for t_sec, sender, msg in entries:
        lines.append(f"- `{_format_hms(t_sec)}` **{sender}** : {msg}")
    lines.append("")
    return "\n".join(lines)


def format_bbb_recording_filename(
    rec: dict, course_name: str, ext: str = ".mp4", include_group_tag: bool = True
) -> str:
    """Construit un nom de fichier lisible et court pour un enregistrement BigBlueButton."""
    raw_title = (rec.get("name") or "").strip()
    # Supprime le préfixe répétitif 'Salle de Travaux Dirigés - ' ; si tronqué ('...'), reprend le nom du cours
    cleaned_title = re.sub(r"^Salle\s+de\s+Travaux\s+Dirig[ée]s\s*[-–:]\s*", "", raw_title, flags=re.I).strip()
    if not cleaned_title or cleaned_title.endswith("..."):
        cleaned_title = course_name
    parts = []
    if rec.get("date_iso"):
        parts.append(rec["date_iso"])
    if include_group_tag and rec.get("group"):
        parts.append(f"[{rec['group']}]")
    parts.append(cleaned_title)
    if rec.get("duration_min"):
        parts.append(f"({rec['duration_min']}min)")
    if len(parts) >= 2 and rec.get("date_iso"):
        base = f"{parts[0]} - {' '.join(parts[1:])}"
    else:
        base = " ".join(parts)
    if not ext.startswith("."):
        ext = "." + ext
    return sanitize_name(f"{base}{ext}", max_len=85, is_file=True)


def _resolve_bbb_group_subdir(rec_dir: Path, group: str) -> tuple:
    """Retourne (dossier_cible, nom_sous_dossier) pour classer les vidéos par groupe (CM, GRP-3, ...)."""
    grp_clean = (group or "").strip()
    if not grp_clean:
        return rec_dir, ""
    grp_folder = sanitize_name(grp_clean, max_len=25)
    target_dir = rec_dir / grp_folder
    return target_dir, grp_folder


def _find_known_recording_file(rec_dir: Path, known: dict, group: str = "") -> Path | None:
    """Retrouve un enregistrement déjà téléchargé (compatible ancien stockage plat et sous-dossiers CM/GRP)."""
    if not known:
        return None
    rel_name = (known.get("filename") or "").strip()
    if not rel_name:
        return None
    # 1. Chemin relatif exact (ex: 'CM/2026-12-07 - ...mp4' ou ancien '2026-11-30 - [CM] ...mp4')
    candidate = rec_dir / rel_name
    if candidate.exists() and candidate.stat().st_size > 0:
        return candidate
    # 2. Fallback si déplacé manuellement dans son sous-dossier de groupe
    grp_name = group or known.get("group") or ""
    if grp_name:
        grp_dir, _ = _resolve_bbb_group_subdir(rec_dir, grp_name)
        moved = grp_dir / Path(rel_name).name
        if moved.exists() and moved.stat().st_size > 0:
            return moved
    return None


def _load_recordings_manifest(rec_dir: Path) -> dict:
    manifest_path = rec_dir / ".unchk_recordings.json"
    if not manifest_path.exists():
        return {"recordings": {}}
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("recordings"), dict):
            return data
    except Exception:
        pass
    return {"recordings": {}}


def _save_recordings_manifest(rec_dir: Path, manifest: dict):
    rec_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = rec_dir / ".unchk_recordings.json"
    tmp_path = rec_dir / ".unchk_recordings.json.tmp"
    tmp_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, manifest_path)


def html_to_markdown(frag: str) -> str:
    if not frag:
        return ""
    frag = re.sub(
        r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
        lambda m: f"[{re.sub(r'<[^>]+>', '', m.group(2)).strip() or m.group(1)}]({m.group(1)})",
        frag,
        flags=re.S | re.I,
    )
    for lvl in range(1, 7):
        frag = re.sub(
            rf"<h{lvl}[^>]*>(.*?)</h{lvl}>",
            lambda m, l=lvl: f"\n{'#' * l} {re.sub(r'<[^>]+>', '', m.group(1)).strip()}\n",
            frag,
            flags=re.S | re.I,
        )
    frag = re.sub(
        r"<li[^>]*>(.*?)</li>",
        lambda m: f"\n- {re.sub(r'<[^>]+>', '', m.group(1)).strip()}",
        frag,
        flags=re.S | re.I,
    )
    frag = re.sub(r"<br\s*/?>", "\n", frag, flags=re.I)
    frag = re.sub(r"</p>", "\n\n", frag, flags=re.I)
    frag = re.sub(r"</div>", "\n", frag, flags=re.I)
    frag = re.sub(r"<[^>]+>", "", frag)
    text = html_lib.unescape(frag).replace("\xa0", " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ------------------------- Téléchargement des modules -------------------------

BOOK_CSS = """<style>
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif;
       max-width: 960px; margin: 2rem auto; padding: 0 1.5rem; line-height: 1.6;
       color: #1f2937; background: #ffffff; }
h1, h2, h3, h4 { color: #0072BC; margin-top: 1.5rem; }
img { max-width: 100%; height: auto; border-radius: 6px; }
pre, code { background: #f3f4f6; padding: 0.2em 0.4em; border-radius: 4px; font-family: Consolas, monospace; }
pre { padding: 1rem; overflow-x: auto; }
table { border-collapse: collapse; width: 100%; margin: 1rem 0; }
th, td { border: 1px solid #d1d5db; padding: 0.5rem 0.75rem; text-align: left; }
th { background: #f3f4f6; }
.book_toc { background: #f8fafc; border-left: 4px solid #00A651; border-radius: 6px;
            padding: 1rem 1.5rem; margin-bottom: 2rem; }
</style>"""


OFFLINE_CSP_META = (
    '<meta http-equiv="Content-Security-Policy" '
    "content=\"default-src 'none'; img-src data: https:; style-src 'unsafe-inline'; font-src data:;\">"
)


def sanitize_offline_html(doc: str) -> str:
    """Supprime le code actif (scripts, handlers inline) et ajoute une CSP hors-ligne stricte."""
    doc = re.sub(r"<script\b[^>]*>.*?</script>", "", doc, flags=re.S | re.I)
    doc = re.sub(r"<(?:object|applet|embed)\b[^>]*>.*?</(?:object|applet|embed)>", "", doc, flags=re.S | re.I)
    doc = re.sub(r'\s+on[a-z]+\s*=\s*(?:"[^"]*"|\'[^\']*\'|[^\s>]+)', "", doc, flags=re.I)
    doc = re.sub(r'(?:href|src)\s*=\s*["\']\s*javascript:[^"\']*["\']', 'href="#"', doc, flags=re.I)
    if "</head>" in doc:
        doc = doc.replace("</head>", f"{OFFLINE_CSP_META}\n{BOOK_CSS}\n</head>", 1)
    return doc


def same_host(url: str, expected_host: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    return parsed.scheme.lower() == "https" and parsed.netloc.lower() == expected_host


def save_bytes_idempotent(data: bytes, dest_dir: Path, filename: str, stats: dict, on_file=None) -> Path:
    dest_resolved = dest_dir.resolve()
    dest_resolved.mkdir(parents=True, exist_ok=True)
    out = fit_path_length(dest_resolved, filename)
    # Garde-fou anti-Path Traversal : le fichier écrit doit rester dans dest_dir
    out_resolved = out.resolve()
    try:
        out_resolved.relative_to(dest_resolved)
    except ValueError as err:
        raise RuntimeError(f"Chemin de sortie hors du dossier autorisé : {filename}") from err
    if out_resolved.exists() and out_resolved.stat().st_size == len(data):
        stats["skipped"] += 1
        if on_file:
            on_file(0, 1, 0)
        return out_resolved
    if out_resolved.exists():
        out_resolved = unique_path(out_resolved)
    out_resolved.write_bytes(data)
    stats["downloaded"] += 1
    stats["bytes"] += len(data)
    if on_file:
        on_file(1, 0, len(data))
    return out_resolved


def save_pluginfile(client: MoodleClient, url: str, dest_dir: Path, fallback_stem: str, stats: dict, on_file=None):
    clean_url = url.replace("&amp;", "&")
    if not same_host(clean_url, client.host):
        return None
    data, final_url, ct, cd = client.fetch_bytes(clean_url)
    if "text/html" in ct.lower() and b"login/index.php" in data[:4000]:
        raise RuntimeError(f"Redirection login sur {clean_url}")
    fname = filename_from_headers(final_url, cd, fallback_stem=fallback_stem, ct=ct)
    return save_bytes_idempotent(data, dest_dir, fname, stats, on_file=on_file)


def download_resource(client: MoodleClient, cm: dict, dest_dir: Path, stats: dict, on_file=None):
    name = sanitize_name(cm["name"], max_len=55)
    data, final_url, ct, cd = client.fetch_bytes(cm["url"])
    saved = []
    if "text/html" not in ct.lower():
        fname = filename_from_headers(final_url, cd, fallback_stem=name, ct=ct)
        saved.append(save_bytes_idempotent(data, dest_dir, fname, stats, on_file=on_file))
    else:
        html = data.decode("utf-8", errors="replace")
        raw = re.findall(r'https?://[^"\'\s<>]+pluginfile\.php/\d+/mod_resource/[^"\'\s<>]+', html)
        seen = set()
        for pf in raw:
            pf_clean = pf.replace("&amp;", "&")
            key = pf_clean.split("?")[0]
            if key in seen or not same_host(pf_clean, client.host):
                continue
            seen.add(key)
            out = save_pluginfile(client, pf_clean, dest_dir, name, stats, on_file=on_file)
            if out:
                saved.append(out)
    return saved


def download_folder(client: MoodleClient, cm: dict, dest_dir: Path, stats: dict, on_file=None):
    html, _, _, _ = client.fetch_text(cm["url"])
    raw = re.findall(r'https?://[^"\'\s<>]+pluginfile\.php/\d+/mod_folder/content/[^"\'\s<>]+', html)
    seen, links = set(), []
    for lk in raw:
        lk_clean = lk.replace("&amp;", "&")
        key = lk_clean.split("?")[0]
        if key not in seen and same_host(lk_clean, client.host):
            seen.add(key)
            links.append(lk_clean)
    if not links:
        return []
    title_low = html_lib.unescape(cm["name"] or "").lower()
    target_dir = dest_dir
    if "ressources" in title_low or "complémentaire" in title_low:
        target_dir = dest_dir / "Ressources"
    elif "enregistrement" in title_low:
        target_dir = dest_dir / "Enregistrements"
    saved = []
    for lk in links:
        try:
            out = save_pluginfile(client, lk, target_dir, "document", stats, on_file=on_file)
            if out:
                saved.append(out)
        except Exception as err:
            stats["errors"].append(f"folder {lk}: {err}")
    return saved


def download_book(client: MoodleClient, cm: dict, dest_dir: Path, stats: dict, inline_images: bool = True, on_file=None):
    cmid = cm["id"]
    name = sanitize_name(cm["name"], max_len=55)
    print_url = f"{client.base_url}/mod/book/tool/print/index.php?id={cmid}"
    book_html, _, _, _ = client.fetch_text(print_url)
    saved = []

    linked = sorted(set(re.findall(r'href="(https?://[^"]+pluginfile\.php[^"]+)"', book_html)))
    doc_exts = (".pdf", ".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".zip", ".rar", ".c", ".py", ".txt", ".sh")
    for lf in linked:
        if any(lf.lower().split("?")[0].endswith(ext) for ext in doc_exts):
            try:
                out = save_pluginfile(client, lf, dest_dir, name, stats, on_file=on_file)
                if out:
                    saved.append(out)
            except Exception as err:
                stats["errors"].append(f"book file {lf}: {err}")

    if inline_images:
        imgs = sorted(set(re.findall(r'src="(https?://[^"]+pluginfile\.php[^"]+)"', book_html)))
        for img_url in imgs:
            clean_url = img_url.replace("&amp;", "&")
            if not same_host(clean_url, client.host):
                continue
            try:
                img_bytes, _, ct, _ = client.fetch_bytes(clean_url)
                mime = ct.split(";")[0].strip() or "image/png"
                if mime != "text/html":
                    b64 = base64.b64encode(img_bytes).decode("ascii")
                    book_html = book_html.replace(f'src="{img_url}"', f'src="data:{mime};base64,{b64}"')
            except Exception as err:
                stats["errors"].append(f"book img {img_url}: {err}")

    book_html = sanitize_offline_html(book_html)
    out = save_bytes_idempotent(book_html.encode("utf-8"), dest_dir, f"{name}.html", stats, on_file=on_file)
    saved.append(out)
    return saved


def download_page(client: MoodleClient, cm: dict, dest_dir: Path, stats: dict, on_file=None):
    name = sanitize_name(cm["name"], max_len=55)
    html, _, _, _ = client.fetch_text(cm["url"])
    m = re.search(r'<div[^>]+role="main"[^>]*>(.*?)</div>\s*</section>', html, re.S)
    content = m.group(1) if m else html
    page_html = sanitize_offline_html(
        f'<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">'
        f"<title>{html_lib.escape(name)}</title></head><body>{content}</body></html>"
    )
    out = save_bytes_idempotent(page_html.encode("utf-8"), dest_dir, f"{name}.html", stats, on_file=on_file)
    return [out]


def download_assign(client: MoodleClient, cm: dict, dest_dir: Path, stats: dict, on_file=None):
    name = sanitize_name(cm["name"], max_len=55)
    html, _, _, _ = client.fetch_text(cm["url"])
    exo_dir = dest_dir / "Exercices"
    saved = []

    raw = re.findall(
        r'https?://[^"\'\s<>]+pluginfile\.php/\d+/mod_assign/(?:introattachment|intro)/[^"\'\s<>]+',
        html,
    )
    seen, att_names = set(), []
    for lk in raw:
        lk_clean = lk.replace("&amp;", "&")
        key = lk_clean.split("?")[0]
        if key in seen or not same_host(lk_clean, client.host):
            continue
        seen.add(key)
        try:
            out = save_pluginfile(client, lk_clean, exo_dir, name, stats, on_file=on_file)
            if out:
                saved.append(out)
                att_names.append(out.name)
        except Exception as err:
            stats["errors"].append(f"assign file {lk_clean}: {err}")

    m_intro = re.search(
        r'<div[^>]+id="intro"[^>]*>(.*?)</div>\s*(?:</div>|<div class="submissionstatustable|<div class="activity-dates|<div class="mt-)',
        html,
        re.S,
    )
    if not m_intro:
        m_intro = re.search(
            r'<div[^>]+class="[^"]*activity-description[^"]*"[^>]*>(.*?)</div>\s*</div>',
            html,
            re.S,
        )
    intro_md = html_to_markdown(m_intro.group(1)) if m_intro else ""
    has_text = len(re.sub(r"\s+", "", intro_md)) > 20

    if has_text or not att_names:
        md_lines = [
            f"# {html_lib.unescape(cm['name'])}",
            "",
            f"- **Lien Moodle :** {cm['url']}",
        ]
        if att_names:
            md_lines.append("- **Fichiers joints :** " + ", ".join(f"`{fn}`" for fn in att_names))
        md_lines.append("")
        if has_text:
            md_lines.extend(["## Énoncé", "", intro_md])
        else:
            md_lines.append("*(Espace de dépôt sans énoncé texte ni fichier joint sur Moodle.)*")
        md_bytes = ("\n".join(md_lines) + "\n").encode("utf-8")
        out_md = save_bytes_idempotent(md_bytes, exo_dir, f"{name}.md", stats, on_file=on_file)
        saved.append(out_md)

    return saved


def download_url_mod(client: MoodleClient, cm: dict, dest_dir: Path, stats: dict, on_file=None):
    name = sanitize_name(cm["name"], max_len=55)
    html, final_url, _, _ = client.fetch_text(cm["url"])
    m = re.search(r'class="urlworkaround"[^>]*>.*?href="([^"]+)"', html, re.S)
    target = html_lib.unescape(m.group(1)) if m else final_url
    content = f"[InternetShortcut]\nURL={target}\n".encode("utf-8")
    out = save_bytes_idempotent(content, dest_dir, f"{name}.url", stats, on_file=on_file)
    return [out], target


def _download_bbb_recordings_list(
    client: MoodleClient,
    recordings: list,
    course_dir: Path,
    course_name: str,
    stats: dict,
    include_chat: bool = True,
    on_file=None,
    on_video_progress=None,
    cancel_event=None,
    force_redownload: bool = False,
    on_video_start=None,
    on_video_done=None,
) -> list:
    """Télécharge en flux une liste précise d'enregistrements BigBlueButton dans <course_dir>/Enregistrements/."""
    if not recordings:
        return []

    rec_dir = course_dir / "Enregistrements"
    rec_dir.mkdir(parents=True, exist_ok=True)
    manifest = _load_recordings_manifest(rec_dir)
    manifest_recs = manifest["recordings"]
    saved = []

    for rec in recordings:
        if cancel_event and cancel_event.is_set():
            break
        rid = str(rec["rid"])
        known = manifest_recs.get(rid)
        known_file = _find_known_recording_file(rec_dir, known, group=rec.get("group", ""))
        if known_file is not None and not force_redownload:
            stats["skipped"] += 1
            stats["videos_skipped"] = stats.get("videos_skipped", 0) + 1
            if on_file:
                on_file(0, 1, 0)
            if on_video_done:
                try:
                    k_size = known_file.stat().st_size
                except OSError:
                    k_size = 0
                on_video_done(course_name, known_file.name, True, k_size, rid=rid)
            saved.append(known_file)
            continue

        if on_video_start:
            on_video_start(course_name, rid, rec)

        try:
            resolved = client.resolve_bbb_video(
                rec["play_url"],
                room_url=rec.get("room_url", ""),
                group_id=rec.get("group_id", 0),
                alt_play_urls=rec.get("alt_play_urls") or [],
            )
        except SessionExpiredError:
            raise
        except Exception as err:
            stats["errors"].append(f"[{course_name}] BBB rid={rid}: {err}")
            if on_video_done:
                on_video_done(course_name, "", False, 0, rid=rid, error=str(err))
            continue

        # Fallback nom de fichier via le titre de la page vidéo si le tableau Moodle était incomplet
        rec_copy = dict(rec)
        if not rec_copy.get("name") and resolved.get("page_title"):
            rec_copy["name"] = resolved["page_title"]

        target_dir, grp_folder = _resolve_bbb_group_subdir(rec_dir, rec_copy.get("group", ""))
        target_dir.mkdir(parents=True, exist_ok=True)
        fname = format_bbb_recording_filename(
            rec_copy, course_name, ext=resolved["ext"], include_group_tag=not bool(grp_folder)
        )
        target_candidate = fit_path_length(target_dir.resolve(), fname)

        # Si retéléchargement forcé ou fichier homonyme déjà présent : versionne proprement en (v2), (v3)...
        if target_candidate.exists() or (force_redownload and known_file is not None):
            stem, ext = os.path.splitext(fname)
            ver = 2
            while ver < 100:
                cand_name = sanitize_name(f"{stem} (v{ver}){ext}", max_len=85, is_file=True)
                if not fit_path_length(target_dir.resolve(), cand_name).exists():
                    fname = cand_name
                    break
                ver += 1

        display_fname = f"{grp_folder}/{fname}" if grp_folder else fname

        def _prog(done_b, total_b, speed_bps, _fname=display_fname):
            if on_video_progress:
                on_video_progress(course_name, _fname, done_b, total_b, speed_bps)

        try:
            final_path, size_bytes = client.stream_download_external(
                resolved["video_url"],
                target_dir,
                fname,
                on_progress=_prog,
                cancel_event=cancel_event,
            )
            stats["downloaded"] += 1
            stats["videos_downloaded"] = stats.get("videos_downloaded", 0) + 1
            stats["bytes"] += size_bytes
            if on_file:
                on_file(1, 0, size_bytes)
            saved.append(final_path)

            chat_rel = ""
            if include_chat and resolved.get("chat_xml_url"):
                try:
                    xml_bytes, _, _, _ = client.fetch_bytes_external(
                        resolved["chat_xml_url"], max_bytes=MAX_CHAT_XML_BYTES, retries=2
                    )
                    chat_md = parse_bbb_chat_xml(xml_bytes, final_path.stem)
                    if chat_md:
                        chat_name = sanitize_name(f"{final_path.stem} - chat.md", max_len=90, is_file=True)
                        chat_path = save_bytes_idempotent(
                            chat_md.encode("utf-8"), target_dir, chat_name, stats, on_file=on_file
                        )
                        chat_rel = f"{grp_folder}/{chat_path.name}" if grp_folder else chat_path.name
                        saved.append(chat_path)
                except Exception:
                    pass

            rel_video = f"{grp_folder}/{final_path.name}" if grp_folder else final_path.name
            manifest_recs[rid] = {
                "filename": rel_video,
                "chat_filename": chat_rel,
                "size": size_bytes,
                "date": rec_copy.get("date_iso", ""),
                "group": rec_copy.get("group", ""),
                "duration_min": rec_copy.get("duration_min", 0),
                "slug": resolved.get("slug", ""),
                "downloaded_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            }
            _save_recordings_manifest(rec_dir, manifest)
            if on_video_done:
                on_video_done(course_name, display_fname, False, size_bytes, rid=rid)

        except DownloadCancelledError:
            stats["cancelled"] = True
            break
        except SessionExpiredError:
            raise
        except Exception as err:
            stats["errors"].append(f"[{course_name}] vidéo '{display_fname}': {err}")
            if on_video_done:
                on_video_done(course_name, display_fname, False, 0, rid=rid, error=str(err))

    return saved


def download_bbb_recordings(
    client: MoodleClient,
    cm: dict,
    course_dir: Path,
    course_name: str,
    stats: dict,
    include_chat: bool = True,
    on_file=None,
    on_video_progress=None,
    cancel_event=None,
    allowed_rids: set = None,
) -> list:
    """Récupère et télécharge en flux les enregistrements BigBlueButton d'une salle (optionnellement filtrés par rid)."""
    recordings = client.get_bbb_recordings(cm.get("url") or "")
    if allowed_rids is not None:
        recordings = [r for r in recordings if str(r["rid"]) in allowed_rids]
    return _download_bbb_recordings_list(
        client,
        recordings,
        course_dir,
        course_name,
        stats,
        include_chat=include_chat,
        on_file=on_file,
        on_video_progress=on_video_progress,
        cancel_event=cancel_event,
    )


def _find_partial_recording_file(rec_dir: Path, rec: dict, course_name: str) -> tuple:
    """Détecte un fichier .part existant correspondant à cet enregistrement (pour afficher [EN PAUSE : X Mo])."""
    if not rec_dir.is_dir():
        return None, 0
    grp = rec.get("group") or ""
    grp_dir, grp_folder = _resolve_bbb_group_subdir(rec_dir, grp)
    search_dirs = [grp_dir] if grp_folder else []
    if rec_dir not in search_dirs:
        search_dirs.append(rec_dir)

    candidates = set()
    for ext in (".mp4", ".m4v", ".webm"):
        candidates.add(format_bbb_recording_filename(rec, course_name, ext=ext, include_group_tag=not bool(grp_folder)) + ".part")
        candidates.add(format_bbb_recording_filename(rec, course_name, ext=ext, include_group_tag=True) + ".part")

    for d in search_dirs:
        if not d.is_dir():
            continue
        for cname in candidates:
            p = d / cname
            if p.exists() and p.stat().st_size > 0:
                return p, p.stat().st_size
        # Fallback souple : date_iso + durée dans un fichier .part du même dossier
        date_iso = (rec.get("date_iso") or "").strip()
        dur = rec.get("duration_min") or 0
        if date_iso:
            dur_tok = f"({dur}min)" if dur else ""
            try:
                for p in d.iterdir():
                    if p.is_file() and p.name.endswith(".part") and p.name.startswith(date_iso):
                        if (not dur_tok or dur_tok in p.name) and p.stat().st_size > 0:
                            return p, p.stat().st_size
            except OSError:
                pass
    return None, 0


def list_course_bbb_recordings(client: MoodleClient, course: dict, out_root: Path) -> list:
    """Liste les métadonnées des enregistrements BBB d'un cours (sans rien télécharger) et indique ceux déjà présents ou en pause."""
    cid = course["id"]
    ue_raw = html_lib.unescape(course.get("coursecategory") or "Autres_Cours")
    cname_raw = html_lib.unescape(course.get("fullname") or f"Cours_{cid}")
    course_dir = resolve_course_dir(course, out_root)
    rec_dir = course_dir / "Enregistrements"
    manifest = _load_recordings_manifest(rec_dir)
    manifest_recs = manifest.get("recordings", {})

    sections = client.get_course_state(cid)
    bbb_cms = [
        cm
        for sec in sections
        for cm in sec["cms"]
        if cm["module"] == "bigbluebuttonbn" and cm.get("url")
    ]
    results = []
    seen = set()
    for bbb_cm in bbb_cms:
        recs = client.get_bbb_recordings(bbb_cm["url"])
        for rec in recs:
            rid = str(rec["rid"])
            key = f"{cid}:{rid}"
            if key in seen:
                continue
            seen.add(key)
            known = manifest_recs.get(rid)
            already = False
            local_video_path = ""
            partial_mb = 0.0
            partial_path = ""
            kf = _find_known_recording_file(rec_dir, known, group=rec.get("group", ""))
            if kf is not None:
                already = True
                local_video_path = str(kf.resolve())
            else:
                pf, psz = _find_partial_recording_file(rec_dir, rec, cname_raw)
                if pf is not None and psz > 0:
                    partial_mb = round(psz / (1024 * 1024), 1)
                    partial_path = str(pf.resolve())
            raw_title = (rec.get("name") or "").strip()
            clean_title = re.sub(
                r"^Salle\s+de\s+Travaux\s+Dirig[ée]s\s*[-–:]\s*", "", raw_title, flags=re.I
            ).strip()
            if not clean_title or clean_title.endswith("..."):
                clean_title = cname_raw
            results.append(
                {
                    "key": key,
                    "rid": rid,
                    "course_id": cid,
                    "course_name": cname_raw,
                    "ue": ue_raw,
                    "name": rec.get("name", ""),
                    "title": clean_title,
                    "group": rec.get("group", ""),
                    "group_id": rec.get("group_id", 0),
                    "room_url": rec.get("room_url", ""),
                    "date_iso": rec.get("date_iso", ""),
                    "timestamp": rec.get("timestamp", 0),
                    "duration_min": rec.get("duration_min", 0),
                    "play_url": rec["play_url"],
                    "alt_play_urls": list(rec.get("alt_play_urls") or []),
                    "already_downloaded": already,
                    "local_path": local_video_path,
                    "partial_mb": partial_mb,
                    "partial_path": partial_path,
                }
            )
    results.sort(key=lambda r: (r["timestamp"], r["rid"]), reverse=True)
    return results


def download_selected_bbb_recordings(
    client: MoodleClient,
    course: dict,
    recordings: list,
    out_root: Path,
    include_chat: bool = True,
    on_start=None,
    on_file=None,
    on_done=None,
    on_video_progress=None,
    cancel_event=None,
    force_redownload: bool = False,
    on_video_start=None,
    on_video_done=None,
) -> dict:
    """Télécharge directement une sélection précise d'enregistrements BBB pour un cours donné."""
    cid = course["id"]
    ue_raw = html_lib.unescape(course.get("coursecategory") or "Autres_Cours")
    cname_raw = html_lib.unescape(course.get("fullname") or f"Cours_{cid}")
    ue_folder = sanitize_name(ue_raw, max_len=55)
    course_folder = sanitize_name(cname_raw, max_len=60)
    if on_start:
        on_start(course_folder)
    course_dir = resolve_course_dir(course, out_root)
    course_dir.mkdir(parents=True, exist_ok=True)
    stats = {
        "cid": cid,
        "ue": ue_folder,
        "course": course_folder,
        "local_dir": str(course_dir.resolve()),
        "downloaded": 0,
        "skipped": 0,
        "videos_downloaded": 0,
        "videos_skipped": 0,
        "bytes": 0,
        "sections": 0,
        "quizzes": 0,
        "errors": [],
    }
    try:
        _download_bbb_recordings_list(
            client,
            recordings,
            course_dir,
            cname_raw,
            stats,
            include_chat=include_chat,
            on_file=on_file,
            on_video_progress=on_video_progress,
            cancel_event=cancel_event,
            force_redownload=force_redownload,
            on_video_start=on_video_start,
            on_video_done=on_video_done,
        )
    except SessionExpiredError:
        raise
    except Exception as err:
        stats["errors"].append(f"[{course_folder}] : {err}")
    if on_done:
        on_done(stats)
    return stats


def list_course_sections_status(client: MoodleClient, course: dict, out_root: Path) -> list:
    """Liste les chapitres/sections téléchargeables d'un cours et indique ceux déjà présents sur disque."""
    cid = course["id"]
    course_dir = resolve_course_dir(course, out_root)
    sections = client.get_course_state(cid)
    results = []
    sec_counter = 0

    for sec in sections:
        sec_num = sec["number"]
        sec_title = html_lib.unescape((sec["title"] or "").strip())
        cms = sec["cms"]
        dl_cms = [
            cm
            for cm in cms
            if cm["module"] in ("resource", "folder", "book", "assign", "url", "page") and cm.get("url")
        ]
        if not dl_cms:
            continue

        if sec_num == 0:
            sec_folder_name = "00 - General"
            disp_num = 0
        else:
            sec_counter += 1
            disp_num = sec_counter
            clean_title = sanitize_name(sec_title or f"Section {sec_num}", max_len=42)
            sec_folder_name = f"{sec_counter:02d} - {clean_title}"

        sec_dir = course_dir / sec_folder_name
        has_local = False
        if sec_dir.is_dir():
            try:
                has_local = any(p.is_file() and not p.name.endswith(".part") for p in sec_dir.rglob("*"))
            except OSError:
                has_local = False

        low_t = sec_title.lower()
        mods = {cm["module"] for cm in dl_cms}
        if mods == {"assign"} or any(k in low_t for k in ("devoir", "travail à rendre", "travail a rendre", "td à rendre")):
            kind = "assign"
        elif any(k in low_t for k in ("évaluation", "evaluation", "sondage")):
            kind = "eval"
        elif sec_num == 0:
            kind = "general"
        else:
            kind = "chapter"

        results.append(
            {
                "number": sec_num,
                "display_num": disp_num,
                "title": sec_title or ("Généralités" if sec_num == 0 else f"Chapitre {disp_num}"),
                "kind": kind,
                "item_count": len(dl_cms),
                "already_downloaded": has_local,
                "local_path": str(sec_dir.resolve()) if has_local else "",
            }
        )
    return results


# ------------------------- Orchestration d'un cours -------------------------

def sync_course(
    client: MoodleClient,
    course: dict,
    out_root: Path,
    inline_images: bool = True,
    on_start=None,
    on_file=None,
    on_done=None,
    include_recordings: bool = False,
    recordings_only: bool = False,
    include_chat: bool = True,
    on_video_progress=None,
    cancel_event=None,
    allowed_sections: set = None,
    on_section_start=None,
    on_section_done=None,
):
    cid = course["id"]
    ue_raw = html_lib.unescape(course.get("coursecategory") or "Autres_Cours")
    cname_raw = html_lib.unescape(course.get("fullname") or f"Cours_{cid}")
    ue_folder = sanitize_name(ue_raw, max_len=55)
    course_folder = sanitize_name(cname_raw, max_len=60)

    if on_start:
        on_start(course_folder)

    course_dir = resolve_course_dir(course, out_root)
    course_dir.mkdir(parents=True, exist_ok=True)

    stats = {
        "cid": cid,
        "ue": ue_folder,
        "course": course_folder,
        "local_dir": str(course_dir.resolve()),
        "downloaded": 0,
        "skipped": 0,
        "videos_downloaded": 0,
        "videos_skipped": 0,
        "bytes": 0,
        "sections": 0,
        "quizzes": 0,
        "errors": [],
    }

    sections = client.get_course_state(cid)
    bbb_cms = []
    for sec in sections:
        for cm in sec["cms"]:
            if cm["module"] == "bigbluebuttonbn" and cm.get("url"):
                bbb_cms.append(cm)

    rec_saved = []
    if include_recordings or recordings_only:
        for bbb_cm in bbb_cms:
            if cancel_event and cancel_event.is_set():
                break
            try:
                rec_saved.extend(
                    download_bbb_recordings(
                        client,
                        bbb_cm,
                        course_dir,
                        cname_raw,
                        stats,
                        include_chat=include_chat,
                        on_file=on_file,
                        on_video_progress=on_video_progress,
                        cancel_event=cancel_event,
                    )
                )
            except SessionExpiredError:
                raise
            except Exception as err:
                stats["errors"].append(f"[{course_folder}] BBB '{bbb_cm.get('name', '')}': {err}")

    if recordings_only:
        if on_done:
            on_done(stats)
        return stats

    index_lines = [
        f"# {cname_raw}",
        "",
        f"- **UE :** {ue_raw}",
        f"- **Lien Moodle :** {client.base_url}/course/view.php?id={cid}",
    ]
    for bbb_cm in bbb_cms:
        index_lines.append(
            f"- **Salle de TD (BigBlueButton) :** [{html_lib.unescape(bbb_cm['name'])}]({bbb_cm['url']})"
        )

    index_lines.extend(["", "## Contenu téléchargé (classé par chapitre / objectif)", ""])
    quiz_lines = []
    sec_counter = 0

    for sec in sections:
        if cancel_event and cancel_event.is_set():
            break
        sec_num = sec["number"]
        sec_title = html_lib.unescape((sec["title"] or "").strip())
        cms = sec["cms"]
        dl_cms = [
            cm
            for cm in cms
            if cm["module"] in ("resource", "folder", "book", "assign", "url", "page") and cm.get("url")
        ]
        q_cms = [cm for cm in cms if cm["module"] == "quiz" and cm.get("url")]

        for q in q_cms:
            stats["quizzes"] += 1
            quiz_lines.append(f"- [Quiz] [{html_lib.unescape(q['name'])}]({q['url']})")

        if not dl_cms:
            continue

        if sec_num == 0:
            sec_folder_name = "00 - General"
        else:
            sec_counter += 1
            clean_title = sanitize_name(sec_title or f"Section {sec_num}", max_len=42)
            sec_folder_name = f"{sec_counter:02d} - {clean_title}"

        if allowed_sections is not None and sec_num not in allowed_sections:
            continue

        if on_section_start:
            on_section_start(course_folder, sec_num, sec_folder_name)

        sec_dir = course_dir / sec_folder_name
        sec_saved = []
        sec_urls = []

        for cm in dl_cms:
            if cancel_event and cancel_event.is_set():
                break
            mtype = cm["module"]
            try:
                if mtype == "resource":
                    sec_saved.extend(download_resource(client, cm, sec_dir, stats, on_file=on_file))
                elif mtype == "folder":
                    sec_saved.extend(download_folder(client, cm, sec_dir, stats, on_file=on_file))
                elif mtype == "book":
                    sec_saved.extend(
                        download_book(client, cm, sec_dir, stats, inline_images=inline_images, on_file=on_file)
                    )
                elif mtype == "page":
                    sec_saved.extend(download_page(client, cm, sec_dir, stats, on_file=on_file))
                elif mtype == "assign":
                    sec_saved.extend(download_assign(client, cm, sec_dir, stats, on_file=on_file))
                elif mtype == "url":
                    outs, target = download_url_mod(client, cm, sec_dir, stats, on_file=on_file)
                    sec_saved.extend(outs)
                    sec_urls.append((html_lib.unescape(cm["name"]), target))
            except Exception as err:
                stats["errors"].append(f"[{course_folder}] S{sec_num} {mtype} '{cm['name']}': {err}")

        if sec_saved:
            stats["sections"] += 1
            index_lines.append(f"### {sec_folder_name}")
            index_lines.append("")
            for p in sorted(set(sec_saved)):
                rel = p.relative_to(course_dir).as_posix()
                index_lines.append(f"- `{rel}`")
            for uname, target in sec_urls:
                index_lines.append(f"- [Lien externe] [{uname}]({target})")
            index_lines.append("")

        if on_section_done and not (cancel_event and cancel_event.is_set()):
            on_section_done(course_folder, sec_num, sec_folder_name)

    if rec_saved:
        index_lines.extend(["## Enregistrements vidéo (BigBlueButton)", ""])
        for p in sorted(set(rec_saved)):
            rel = p.relative_to(course_dir).as_posix()
            index_lines.append(f"- `{rel}`")
        index_lines.append("")

    if quiz_lines:
        index_lines.extend(["## Quiz & tests en ligne (Moodle)", ""])
        index_lines.extend(quiz_lines)
        index_lines.append("")

    index_path = course_dir / "Index_du_cours.md"
    if allowed_sections is None or not index_path.exists():
        index_path.write_text("\n".join(index_lines), encoding="utf-8")
    if on_done:
        on_done(stats)
    return stats


# ------------------------- Sélection interactive -------------------------

def parse_selection(expr: str, courses: list) -> list:
    expr = expr.strip()
    if not expr or expr.lower() in ("all", "tous", "tout", "*"):
        return courses
    if expr.startswith("/"):
        kw = expr[1:].strip().lower()
        return [
            c
            for c in courses
            if kw in (c.get("fullname", "") + " " + c.get("coursecategory", "")).lower()
        ]

    selected_idx = set()
    for part in expr.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            if a.strip().isdigit() and b.strip().isdigit():
                for i in range(int(a), int(b) + 1):
                    if 1 <= i <= len(courses):
                        selected_idx.add(i - 1)
        elif part.isdigit():
            i = int(part)
            if 1 <= i <= len(courses):
                selected_idx.add(i - 1)
    return [courses[i] for i in sorted(selected_idx)]


def get_course_local_status(course: dict, out_root: Path) -> dict:
    """Vérifie si un cours ou ses vidéos existent déjà dans out_root et renvoie le chemin local exact."""
    course_dir = resolve_course_dir(course, out_root).resolve()
    has_docs = (course_dir / "Index_du_cours.md").exists()
    if not has_docs and course_dir.is_dir():
        # Reconnaît aussi un dossier créé à la main qui contient déjà des sous-dossiers ou fichiers de cours
        try:
            has_docs = any(
                (p.is_file() and p.suffix.lower() in (".pdf", ".docx", ".pptx", ".html", ".md"))
                or (p.is_dir() and p.name != "Enregistrements")
                for p in course_dir.iterdir()
            )
        except OSError:
            pass
    rec_dir = course_dir / "Enregistrements"
    video_count = 0
    if rec_dir.is_dir():
        video_count = sum(1 for p in rec_dir.rglob("*") if p.is_file() and p.suffix.lower() in (".mp4", ".m4v", ".webm"))
    exists = has_docs or video_count > 0
    return {
        "exists": exists,
        "has_docs": has_docs,
        "video_count": video_count,
        "local_path": str(course_dir) if exists else "",
    }


def print_course_menu(courses: list, out_root: Path = None):
    print(f"\n{C_BOLD}{C_BLUE}Cours trouvés ({len(courses)}) :{C_RESET}")
    if out_root is not None:
        print(
            f"{C_BLUE}┌──────────────────────────────────────────────────────────────────────┐{C_RESET}\n"
            f"{C_BLUE}│{C_RESET} {C_GREEN}Info :{C_RESET} un cours ou une vidéo déjà présent(e) dans ton dossier ne     {C_BLUE}│{C_RESET}\n"
            f"{C_BLUE}│{C_RESET} sera pas retéléchargé(e) ; son chemin sur ton PC s'affiche dessous. {C_BLUE}│{C_RESET}\n"
            f"{C_BLUE}└──────────────────────────────────────────────────────────────────────┘{C_RESET}\n"
        )
    else:
        print()
    current_ue = None
    for idx, c in enumerate(courses, start=1):
        ue = html_lib.unescape(c.get("coursecategory") or "Sans UE")
        name = html_lib.unescape(c.get("fullname") or "")
        lvl = c.get("_level") or ""
        sem = c.get("_semester") or ""
        tag_txt = " ".join(x for x in (lvl, sem) if x)
        sem_tag = f" {C_CYAN}[{tag_txt}]{C_RESET}" if tag_txt else ""
        if ue != current_ue:
            current_ue = ue
            print(f"  {C_ORANGE}{C_BOLD}[{ue}]{C_RESET}")
        local_line = ""
        if out_root is not None:
            st = get_course_local_status(c, out_root)
            if st["exists"]:
                parts = []
                if st["has_docs"]:
                    parts.append("cours")
                if st["video_count"]:
                    parts.append(f"{st['video_count']} vidéo(s)")
                local_line = f"\n       {C_GREEN}↳ Déjà sur ton PC ({', '.join(parts)}) :{C_RESET} {C_DIM}{st['local_path']}{C_RESET}"
        print(f"    {C_GREEN}{idx:2d}.{C_RESET} {name}{sem_tag} {C_DIM}(id={c['id']}){C_RESET}{local_line}")
    print()


# ------------------------- Point d'entrée CLI / GUI -------------------------

def build_parser():
    p = argparse.ArgumentParser(
        prog="unchk_offline.py",
        description="Télécharge et organise hors-ligne tes cours et enregistrements vidéo BigBlueButton UN-CHK.",
    )
    p.add_argument("--gui", action="store_true", help="Ouvre l'interface graphique moderne dans ton navigateur local")
    p.add_argument("--cli", action="store_true", help="Force le mode terminal (utile avec la version .exe)")
    p.add_argument("--port", type=int, default=8765, help="Port local pour --gui (défaut : 8765)")
    p.add_argument("-u", "--url", help="URL de ta plateforme Moodle (ex: https://istne0fgp135.unchk.sn)")
    p.add_argument("-s", "--session", help="Cookie MoodleSession (préférer la saisie interactive ou MOODLE_SESSION)")
    p.add_argument("-o", "--output", default="./Cours_UNCHK", help="Dossier de destination (défaut : ./Cours_UNCHK)")
    p.add_argument("-c", "--courses", help="Sélection : 'all', numéros '1,3,5-10', ou '/motcle'")
    p.add_argument(
        "--semester",
        default=None,
        help="Filtre semestre : 'current' (en cours), 'all' (tous), ou 'S1', 'S2'...",
    )
    p.add_argument(
        "--recordings",
        action="store_true",
        help="Télécharge aussi les enregistrements vidéo BigBlueButton des salles de TD",
    )
    p.add_argument(
        "--recordings-only",
        action="store_true",
        help="Télécharge uniquement les enregistrements vidéo BigBlueButton (sans retélécharger les documents)",
    )
    p.add_argument(
        "--no-chat",
        action="store_true",
        help="Ne sauvegarde pas le fichier chat .md à côté des vidéos BigBlueButton",
    )
    p.add_argument(
        "--watch",
        nargs="?",
        const=WATCH_DEFAULT_MINUTES,
        type=int,
        default=None,
        metavar="MINUTES",
        help=f"Mode veille : scanne les nouvelles vidéos BBB toutes les N minutes tant que le PC reste allumé (défaut : {WATCH_DEFAULT_MINUTES})",
    )
    p.add_argument("-w", "--workers", type=int, default=4, help="Cours téléchargés en parallèle (défaut : 4)")
    p.add_argument("--list-only", action="store_true", help="Affiche seulement tes UE et cours sans télécharger")
    p.add_argument("--no-inline-images", action="store_true", help="Ne pas embarquer les images dans les livres .html")
    p.add_argument("--no-anim", action="store_true", help="Désactive les animations du terminal")
    p.add_argument("--version", action="version", version=f"unchk-offline {__version__}")
    return p


def run_watch_cli(client: MoodleClient, chosen: list, out_root: Path, interval_min: int, include_chat: bool, animate: bool):
    """Mode veille terminal : vérifie régulièrement Moodle, garde la session vivante et télécharge chaque nouvelle vidéo BBB."""
    interval_min = max(WATCH_MIN_MINUTES, min(interval_min, WATCH_MAX_MINUTES))
    sep = f"{C_BLUE}{'=' * 20}{C_GREEN}{'=' * 22}{C_ORANGE}{'=' * 20}{C_RESET}"
    print(f"\n{sep}")
    print(
        f"  {C_BLUE}{C_BOLD}MODE VEILLE ACTIF{C_RESET} : surveillance de {C_BOLD}{len(chosen)} cours{C_RESET} "
        f"toutes les {C_ORANGE}{interval_min} min{C_RESET}"
    )
    print(f"  {C_DIM}Dossier : {out_root} | Arrêt propre : Ctrl+C{C_RESET}")
    print(f"{sep}\n")

    cycle = 0
    total_videos = 0
    cancel_event = threading.Event()
    try:
        while True:
            cycle += 1
            now_str = datetime.datetime.now().strftime("%H:%M:%S")
            print(f"{C_BLUE}[{now_str}]{C_RESET} Passage #{cycle} : vérification des salles BigBlueButton...", flush=True)
            try:
                client.ping_session()
            except SessionExpiredError as err:
                print(f"\n{C_RED}[SESSION EXPIRÉE] {err}{C_RESET}")
                print(f"{C_DIM}Relance avec un nouveau cookie MoodleSession pour reprendre la veille.{C_RESET}\n")
                return

            cycle_new = 0
            cycle_mb = 0.0
            for c in chosen:
                try:
                    def _cli_vprog(cname, fname, done_b, total_b, speed_bps):
                        done_mb = done_b / (1024 * 1024)
                        if total_b > 0:
                            tot_mb = total_b / (1024 * 1024)
                            pct = min(100, int((done_b / total_b) * 100))
                            spd = f" ({speed_bps / (1024 * 1024):.1f} Mo/s)" if speed_bps > 0 else ""
                            sys.stdout.write(f"\r    {C_ORANGE}↓{C_RESET} {fname[:45]} : {pct:3d}% {done_mb:.1f}/{tot_mb:.1f} Mo{spd}   ")
                        else:
                            sys.stdout.write(f"\r    {C_ORANGE}↓{C_RESET} {fname[:45]} : {done_mb:.1f} Mo   ")
                        sys.stdout.flush()

                    st = sync_course(
                        client,
                        c,
                        out_root,
                        include_recordings=True,
                        recordings_only=True,
                        include_chat=include_chat,
                        on_video_progress=_cli_vprog if USE_COLOR else None,
                        cancel_event=cancel_event,
                    )
                    if st["videos_downloaded"] > 0:
                        if USE_COLOR:
                            sys.stdout.write("\r" + " " * 110 + "\r")
                        mb = st["bytes"] / (1024 * 1024)
                        cycle_new += st["videos_downloaded"]
                        cycle_mb += mb
                        total_videos += st["videos_downloaded"]
                        print(
                            f"  {C_GREEN}✔{C_RESET} {C_BOLD}{st['course']}{C_RESET} : "
                            f"{st['videos_downloaded']} nouvelle(s) vidéo(s) ({mb:.1f} Mo)",
                            flush=True,
                        )
                    for e in st["errors"]:
                        print(f"  {C_RED}✖{C_RESET} {e}", flush=True)
                except SessionExpiredError as err:
                    print(f"\n{C_RED}[SESSION EXPIRÉE] {err}{C_RESET}")
                    return
                except Exception as err:
                    print(f"  {C_RED}✖ Erreur {c.get('fullname', '')} :{C_RESET} {err}", flush=True)

            if cycle_new == 0:
                print(f"  {C_DIM}Aucune nouvelle vidéo détectée (total session : {total_videos}).{C_RESET}", flush=True)
            else:
                print(
                    f"  {C_GREEN}Passage #{cycle} terminé :{C_RESET} {cycle_new} vidéo(s) ({cycle_mb:.1f} Mo) enregistrée(s).",
                    flush=True,
                )

            next_dt = datetime.datetime.now() + datetime.timedelta(minutes=interval_min)
            print(
                f"  {C_DIM}Prochaine vérification prévue à {next_dt.strftime('%H:%M:%S')} (session Moodle maintenue)...{C_RESET}\n",
                flush=True,
            )
            time.sleep(interval_min * 60)
    except KeyboardInterrupt:
        cancel_event.set()
        print(f"\n{C_ORANGE}Mode veille arrêté proprement ({total_videos} vidéo(s) téléchargée(s) durant la veille).{C_RESET}\n")


def parse_video_selection(expr: str, recordings: list) -> list:
    """Parse une sélection terminal de vidéos : 'new', 'last', 'all', ou numéros ('1', '1,3', '1-4')."""
    low = (expr or "new").strip().lower()
    if low in ("", "new", "nouvelles", "nouvelle"):
        return [r for r in recordings if not r.get("already_downloaded")]
    if low in ("all", "tous", "toutes", "*"):
        return list(recordings)
    if low in ("last", "derniere", "dernière"):
        picked = []
        seen_c = set()
        for r in recordings:
            if r["course_id"] not in seen_c:
                seen_c.add(r["course_id"])
                picked.append(r)
        return picked
    selected_idx = set()
    for part in low.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            if a.strip().isdigit() and b.strip().isdigit():
                for i in range(int(a), int(b) + 1):
                    if 1 <= i <= len(recordings):
                        selected_idx.add(i - 1)
        elif part.isdigit():
            i = int(part)
            if 1 <= i <= len(recordings):
                selected_idx.add(i - 1)
    return [recordings[i] for i in sorted(selected_idx)]


def _prompt_output_dir_cli(default_out: str, interactive: bool = True, allow_back: bool = False) -> Path | None:
    """Demande le dossier de destination en dernier (supporte guillemets Windows, 'p' Parcourir et 'r' Retour)."""
    if not interactive:
        out_root = validate_output_dir(default_out)
        out_root.mkdir(parents=True, exist_ok=True)
        remember_output_dir(str(out_root))
        return out_root

    back_hint = ", 'r' pour revenir" if allow_back else ""
    while True:
        print(f"\n{C_BLUE}{C_BOLD}Dossier de destination{C_RESET} {C_DIM}[{default_out}]{C_RESET}")
        print(f"  {C_DIM}(Entrée pour garder, colle un chemin avec/sans guillemets, 'p' pour Parcourir{back_hint}){C_RESET}")
        raw = input(f"  {C_ORANGE}>{C_RESET} Dossier : ").strip()
        if allow_back and raw.lower() in ("r", "retour", "back"):
            return None
        if raw.lower() in ("p", "parcourir", "browse"):
            try:
                picked = pick_folder_in_os(default_out)
                if picked:
                    raw = picked
                    print(f"  {C_GREEN}✔ Dossier choisi :{C_RESET} {C_BOLD}{raw}{C_RESET}")
                else:
                    print(f"  {C_DIM}Sélection annulée.{C_RESET}")
                    continue
            except Exception as err:
                print(f"  {C_RED}Impossible d'ouvrir le sélecteur :{C_RESET} {err}")
                continue
        candidate = raw or default_out
        try:
            out_root = validate_output_dir(candidate)
            out_root.mkdir(parents=True, exist_ok=True)
            remember_output_dir(str(out_root))
            return out_root
        except (ValueError, OSError) as err:
            print(f"  {C_RED}Chemin invalide :{C_RESET} {err}")


def _print_friendly_errors_cli(raw_errors: list) -> None:
    """Affiche une explication claire des erreurs (sans jargon technique brut ; le détail reste accessible via 'd')."""
    if not raw_errors:
        return
    seen_summaries = []
    for e in raw_errors:
        s = format_user_error(e)["summary"]
        if s not in seen_summaries:
            seen_summaries.append(s)
    print(f"\n{C_ORANGE}{C_BOLD}Problème détecté :{C_RESET}")
    for s in seen_summaries:
        print(f"  - {s}")
    print(f"  {C_DIM}(Tape 'd' dans le menu ci-dessous si tu veux voir les détails techniques exacts.){C_RESET}")


def _print_cli_updates_and_announcements(info: dict) -> None:
    """Affiche proprement dans le terminal une nouvelle version GitHub ou une annonce Bitox."""
    if not isinstance(info, dict):
        return
    upd = info.get("update")
    if upd:
        print(f"\n{C_GREEN}{C_BOLD}Nouvelle mise à jour disponible : v{upd['version']}{C_RESET} {C_DIM}(installée : v{__version__}){C_RESET}")
        for note in (upd.get("notes") or [])[:5]:
            print(f"  {C_GREEN}-{C_RESET} {note}")
        print(f"  {C_CYAN}Télécharger :{C_RESET} {upd.get('download_url') or GITHUB_RELEASES_PAGE}")
    ann = info.get("announcement")
    if ann:
        col = C_ORANGE if ann.get("level") == "warning" else C_CYAN
        print(f"\n{col}{C_BOLD}[Info Bitox] {ann.get('title', 'Annonce')}{C_RESET}")
        print(f"  {ann.get('message', '')}")
        if ann.get("link_url"):
            lbl = ann.get("link_label") or "Lien"
            print(f"  {C_CYAN}{lbl} :{C_RESET} {ann['link_url']}")


def _prompt_cli_bug_report(cfg: dict, base_url: str = "", action_label: str = "Terminal", errors: list = None) -> None:
    """Menu terminal pour signaler un bug à Bitox par WhatsApp, Email ou copier le rapport."""
    import webbrowser
    links = build_bug_report_links(
        promo=cfg.get("last_promo") or "",
        filiere=cfg.get("last_filiere") or "",
        base_url=base_url,
        action_label=action_label,
        errors=errors,
    )
    print(f"\n{C_ORANGE}{C_BOLD}Signaler un bug à Bitox{C_RESET} {C_DIM}(ton cookie et tes dossiers personnels ne sont jamais inclus){C_RESET}")
    print(f"  {C_GREEN}1.{C_RESET} Ouvrir WhatsApp (+221 78 680 01 12)")
    print(f"  {C_GREEN}2.{C_RESET} Ouvrir Email ({SUPPORT_EMAIL})")
    print(f"  {C_GREEN}3.{C_RESET} Afficher le rapport pré-rempli à copier")
    print(f"  {C_DIM}Entrée pour annuler{C_RESET}")
    ch = input(f"  {C_ORANGE}>{C_RESET} Ton choix : ").strip().lower()
    if ch in ("1", "w", "whatsapp"):
        try:
            webbrowser.open(links["whatsapp_url"])
            print(f"  {C_GREEN}✔  WhatsApp ouvert dans ton navigateur.{C_RESET}")
        except Exception:
            print(f"  {C_CYAN}Lien WhatsApp :{C_RESET} {links['whatsapp_url']}")
    elif ch in ("2", "e", "email", "mail"):
        try:
            webbrowser.open(links["email_url"])
            print(f"  {C_GREEN}✔  Messagerie ouverte vers {SUPPORT_EMAIL}.{C_RESET}")
        except Exception:
            print(f"  {C_CYAN}Email :{C_RESET} {SUPPORT_EMAIL}")
            print(f"\n{links['body']}\n")
    elif ch in ("3", "c", "copier", "texte"):
        print(f"\n{C_CYAN}--- Début du rapport ---{C_RESET}")
        print(links["body"])
        print(f"{C_CYAN}--- Fin du rapport ---{C_RESET}")
        print(f"  {C_DIM}WhatsApp : +221 78 680 01 12  |  Email : {SUPPORT_EMAIL}{C_RESET}\n")


def _prompt_course_sections_cli(client: MoodleClient, course: dict, out_root: Path, animate: bool):
    """Propose le téléchargement chapitre par chapitre lorsqu'un seul cours est sélectionné."""
    ans = input(
        f"  {C_ORANGE}>{C_RESET} Tout le cours ({C_BOLD}Entrée{C_RESET}) ou choisir des chapitres précis ({C_BOLD}c{C_RESET}, 'r' retour) : "
    ).strip().lower()
    if ans in ("r", "retour", "back"):
        return "back"
    if ans not in ("c", "chap", "chapitre", "chapitres"):
        return None
    try:
        with Spinner("Chargement des chapitres du cours", animate=animate):
            secs = list_course_sections_status(client, course, out_root)
    except Exception as err:
        print(f"  {C_ORANGE}Impossible de lister les chapitres ({format_user_error(str(err))['summary']}). Téléchargement complet.{C_RESET}")
        return None
    if not secs:
        return None
    while True:
        print(f"\n{C_BLUE}{C_BOLD}Chapitres disponibles ({len(secs)}) :{C_RESET}")
        for idx, s in enumerate(secs, start=1):
            st_lbl = f" {C_DIM}[déjà sur ton PC]{C_RESET}" if s.get("already_downloaded") else f" {C_GREEN}[NOUVEAU]{C_RESET}"
            print(f"  {C_GREEN}{idx:2d}.{C_RESET} {C_BOLD}{s['title']}{C_RESET} {C_DIM}({s['resource_count']} éléments){C_RESET}{st_lbl}")
        raw = input(
            f"  {C_ORANGE}>{C_RESET} Chapitres à télécharger (ex: 1,3 ou Entrée=tous, 'r'=retour) : "
        ).strip()
        if raw.lower() in ("r", "retour", "back"):
            return "back"
        if not raw or raw.lower() in ("all", "tous", "*"):
            return None
        chosen_nums = set()
        for tok in raw.replace(";", ",").split(","):
            tok = tok.strip()
            if not tok:
                continue
            if "-" in tok:
                parts = tok.split("-", 1)
                if parts[0].strip().isdigit() and parts[1].strip().isdigit():
                    a, b = int(parts[0].strip()), int(parts[1].strip())
                    for k in range(min(a, b), max(a, b) + 1):
                        if 1 <= k <= len(secs):
                            chosen_nums.add(secs[k - 1]["number"])
            elif tok.isdigit():
                k = int(tok)
                if 1 <= k <= len(secs):
                    chosen_nums.add(secs[k - 1]["number"])
        if chosen_nums:
            return chosen_nums
        print(f"  {C_ORANGE}Aucun numéro valide reconnu.{C_RESET}")


def _execute_picked_videos_cli(
    client: MoodleClient,
    jobs: list,
    out_root: Path,
    include_chat: bool,
    animate: bool,
    force_redownload: bool = False,
) -> tuple:
    """Exécute (ou reprend) le téléchargement d'une sélection précise de vidéos BBB."""
    total_vids_req = sum(len(recs) for _, recs in jobs)
    all_recs = [r for _, recs in jobs for r in recs]
    print(f"\n{C_BLUE}{C_BOLD}Téléchargement de {total_vids_req} vidéo(s){C_RESET} :")
    for c, _ in jobs:
        cdir = resolve_course_dir(c, out_root) / "Enregistrements"
        print(f"  {C_DIM}↳ {c.get('fullname', '')} → {cdir}{C_RESET}")
    print()

    t0 = time.time()
    all_stats = []
    cancel_event = threading.Event()
    paused = False
    progress = TerminalProgress(total_vids_req, animate=animate, unit_label="vidéos")
    progress.start()
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    try:
        futs = [
            ex.submit(
                download_selected_bbb_recordings,
                client,
                c,
                recs,
                out_root,
                include_chat,
                progress.course_started,
                progress.file_progress,
                progress.course_finished,
                progress.video_progress,
                cancel_event,
                force_redownload,
                None,
                progress.video_finished,
            )
            for c, recs in jobs
        ]
        for fut in concurrent.futures.as_completed(futs):
            try:
                all_stats.append(fut.result())
            except Exception as err:
                all_stats.append({"downloaded": 0, "skipped": 0, "videos_downloaded": 0, "bytes": 0, "errors": [str(err)]})
    except KeyboardInterrupt:
        paused = True
        cancel_event.set()
        for fut in futs:
            try:
                all_stats.append(fut.result(timeout=5))
            except Exception:
                pass
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
        tot_vids_now = sum(s.get("videos_downloaded", 0) for s in all_stats)
        tot_skip_now = sum(s.get("skipped", 0) for s in all_stats)
        tot_err_now = sum(len(s.get("errors", [])) for s in all_stats)
        failed_stop = (not paused) and (tot_err_now > 0) and (tot_vids_now == 0) and (tot_skip_now == 0)
        progress.stop(paused=paused, failed=failed_stop)

    elapsed = time.time() - t0
    tot_vids = sum(s.get("videos_downloaded", 0) for s in all_stats)
    tot_skip = sum(s.get("skipped", 0) for s in all_stats)
    tot_mb = sum(s.get("bytes", 0) for s in all_stats) / (1024 * 1024)
    raw_errors = [e for s in all_stats for e in s.get("errors", [])]
    tot_err = len(raw_errors)

    sep = f"{C_BLUE}{'=' * 20}{C_GREEN}{'=' * 22}{C_ORANGE}{'=' * 20}{C_RESET}"
    print(f"\n{sep}")
    if paused:
        print(f"  {C_ORANGE}{C_BOLD}Téléchargement mis en pause après {elapsed:.1f}s{C_RESET}")
        print(f"  {C_DIM}Les fichiers partiels (.part) sont conservés pour reprendre exactement ici.{C_RESET}")
    elif tot_err and tot_vids == 0 and tot_skip == 0:
        print(f"  {C_RED}{C_BOLD}Interrompu par une erreur après {elapsed:.1f}s{C_RESET}")
        print(f"  {C_DIM}Les fichiers partiels (.part) sont conservés pour reprendre exactement ici.{C_RESET}")
    elif tot_err:
        print(f"  {C_ORANGE}{C_BOLD}Terminé avec {tot_err} erreur(s) en {elapsed:.1f}s{C_RESET}")
    else:
        print(f"  {C_GREEN}{C_BOLD}✔  TERMINÉ en {elapsed:.1f}s !{C_RESET}")
    print(f"  {C_BLUE}•{C_RESET} Vidéos téléchargées           : {C_BOLD}{tot_vids}{C_RESET} ({tot_mb:.2f} Mo)")
    print(f"  {C_BLUE}•{C_RESET} Déjà présentes (ignorées)     : {tot_skip}")
    print(f"  {C_BLUE}•{C_RESET} Erreurs                       : {C_RED if tot_err else C_GREEN}{tot_err}{C_RESET}")
    print(f"  {C_BLUE}•{C_RESET} Dossier                       : {C_ORANGE}{out_root}{C_RESET}")
    print(sep)
    _print_friendly_errors_cli(raw_errors)
    print()
    status = "paused" if paused else ("error" if tot_err else "done")
    if paused or tot_err:
        vid_lbl = all_recs[0]["title"] if len(all_recs) == 1 else f"{len(all_recs)} vidéos de TD"
        save_paused_job(
            {
                "kind": "videos",
                "label": vid_lbl,
                "base_url": client.base_url,
                "output_dir": str(out_root),
                "course_ids": [c["id"] for c, _ in jobs],
                "recording_keys": [r["key"] for r in all_recs if r.get("key")],
                "include_chat": include_chat,
                "force_redownload": force_redownload,
                "percent": round(progress._last_pct, 1),
                "saved_at": time.strftime("%Y-%m-%d %H:%M"),
            }
        )
    else:
        clear_paused_job()
    return (status, out_root, raw_errors)


def run_pick_videos_cli(
    client: MoodleClient,
    chosen: list,
    preview_out: Path,
    default_out_str: str,
    interactive_out: bool,
    include_chat: bool,
    animate: bool,
    allow_back: bool = False,
) -> tuple:
    """Mode interactif terminal : liste les vidéos BBB, laisse choisir les séances, puis demande le dossier à la fin."""
    found = []
    with Spinner(f"Analyse des salles BigBlueButton ({len(chosen)} cours)", animate=animate):
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            futs = [ex.submit(list_course_bbb_recordings, client, c, preview_out) for c in chosen]
            for f in concurrent.futures.as_completed(futs):
                try:
                    found.extend(f.result())
                except SessionExpiredError:
                    raise
                except Exception as err:
                    print(f"  {C_RED}✖ Erreur scan :{C_RESET} {format_user_error(str(err))['summary']}", flush=True)

    if not found:
        print(f"\n{C_ORANGE}Aucun enregistrement vidéo BigBlueButton trouvé dans ces cours.{C_RESET}\n")
        return ("empty", preview_out, [], [])

    found.sort(key=lambda r: (r["timestamp"], r["course_name"], r["rid"]), reverse=True)
    while True:
        print(f"\n{C_BOLD}{C_BLUE}Vidéos BigBlueButton trouvées ({len(found)}) :{C_RESET}\n")
        cur_course = None
        for idx, r in enumerate(found, start=1):
            if r["course_name"] != cur_course:
                cur_course = r["course_name"]
                print(f"  {C_ORANGE}{C_BOLD}[{cur_course}]{C_RESET}")
            dt_txt = r["date_iso"] or "Date inconnue"
            grp_txt = f" {C_CYAN}[{r['group']}]{C_RESET}" if r.get("group") else ""
            dur_txt = f" ({r['duration_min']} min)" if r.get("duration_min") else ""
            if r.get("already_downloaded"):
                st_txt = f" {C_DIM}[déjà sur disque]{C_RESET}"
            elif r.get("partial_mb", 0) > 0:
                st_txt = f" {C_ORANGE}[EN PAUSE : {r['partial_mb']:.1f} Mo]{C_RESET}"
            else:
                st_txt = f" {C_GREEN}[NOUVELLE]{C_RESET}"
            path_line = f"\n       {C_GREEN}↳ Déjà sur ton PC :{C_RESET} {C_DIM}{r['local_path']}{C_RESET}" if r.get("local_path") else ""
            print(f"    {C_GREEN}{idx:2d}.{C_RESET} {C_BOLD}{dt_txt}{C_RESET}{grp_txt} {r['title']}{dur_txt}{st_txt}{path_line}")

        print()
        print(f"  {C_GREEN}*{C_RESET} Entrée ou {C_BOLD}new{C_RESET}  : toutes les nouvelles vidéos (et celles en pause)")
        print(f"  {C_GREEN}*{C_RESET} {C_BOLD}last{C_RESET}           : uniquement la dernière séance de chaque cours")
        print(f"  {C_GREEN}*{C_RESET} Ex: {C_BOLD}1{C_RESET} ou {C_BOLD}1,3{C_RESET}   : uniquement ces numéros")
        if allow_back:
            print(f"  {C_GREEN}*{C_RESET} {C_BOLD}r{C_RESET}              : revenir au choix des cours")
        pick_expr = input(f"  {C_ORANGE}>{C_RESET} Vidéos à télécharger [new] : ").strip()
        if allow_back and pick_expr.lower() in ("r", "retour", "back"):
            return ("back", preview_out, [], [])
        picked = parse_video_selection(pick_expr, found)
        if not picked:
            print(f"{C_ORANGE}Aucune vidéo sélectionnée (ou toutes déjà sur ton PC).{C_RESET}\n")
            return ("empty", preview_out, [], [])

        force_redl = False
        already_picked = [r for r in picked if r.get("already_downloaded")]
        if already_picked:
            print(f"\n  {C_CYAN}Info :{C_RESET} {len(already_picked)} vidéo(s) sélectionnée(s) sont déjà sur ton PC :")
            for ar in already_picked[:3]:
                if ar.get("local_path"):
                    print(f"    {C_DIM}↳ {ar['local_path']}{C_RESET}")
            redl_ans = input(
                f"  {C_ORANGE}>{C_RESET} Retélécharger quand même en nouvelle version (v2) ? [o/N] : "
            ).strip().lower()
            force_redl = redl_ans in ("o", "oui", "y", "yes")

        out_root = _prompt_output_dir_cli(default_out_str, interactive=interactive_out, allow_back=allow_back)
        if out_root is None:
            continue
        break

    courses_by_id = {c["id"]: c for c in chosen}
    by_course = {}
    for r in picked:
        by_course.setdefault(r["course_id"], []).append(r)
    jobs = [(courses_by_id[cid], recs) for cid, recs in by_course.items() if cid in courses_by_id]

    status, out_root, raw_errors = _execute_picked_videos_cli(
        client, jobs, out_root, include_chat, animate, force_redownload=force_redl
    )
    return (status, out_root, jobs, raw_errors)


def _prompt_secret_stars(prompt: str) -> str:
    """Lit un secret dans le terminal en affichant des '*' (compatible copier-coller Windows/WSL/Linux/macOS)."""
    if not sys.stdin.isatty():
        return getpass.getpass(prompt)

    sys.stdout.write(prompt)
    sys.stdout.flush()
    chars = []

    if os.name == "nt":
        import msvcrt
        while True:
            ch = msvcrt.getwch()
            if ch in ("\r", "\n"):
                sys.stdout.write("\n")
                sys.stdout.flush()
                return "".join(chars)
            if ch == "\x03":
                sys.stdout.write("\n")
                sys.stdout.flush()
                raise KeyboardInterrupt
            if ch in ("\x00", "\xe0"):
                msvcrt.getwch()  # Ignore touches spéciales (flèches, F1..F12)
                continue
            if ch in ("\x08", "\x7f"):
                if chars:
                    chars.pop()
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
                continue
            if ch >= " ":
                chars.append(ch)
                sys.stdout.write("*")
                sys.stdout.flush()
    else:
        import termios
        import tty
        fd = sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            while True:
                b = os.read(fd, 1)
                if not b:
                    sys.stdout.write("\r\n")
                    sys.stdout.flush()
                    return "".join(chars)
                ch = b.decode("utf-8", errors="ignore")
                if ch in ("\r", "\n"):
                    sys.stdout.write("\r\n")
                    sys.stdout.flush()
                    return "".join(chars)
                if ch == "\x03":
                    sys.stdout.write("\r\n")
                    sys.stdout.flush()
                    raise KeyboardInterrupt
                if ch == "\x1b":
                    # Ignore séquences d'échappement ANSI (flèches, bracketed paste \x1b[200~ / \x1b[201~)
                    nxt = os.read(fd, 1)
                    if nxt == b"[":
                        while True:
                            c2 = os.read(fd, 1)
                            if not c2 or (b"@" <= c2 <= b"~"):
                                break
                    continue
                if ch in ("\x7f", "\x08"):
                    if chars:
                        chars.pop()
                        sys.stdout.write("\b \b")
                        sys.stdout.flush()
                    continue
                if ch and ch >= " ":
                    chars.append(ch)
                    sys.stdout.write("*")
                    sys.stdout.flush()
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


def _cli_connect_flow(args, cfg: dict, animate: bool, force_change: bool = False):
    """Étapes 1 et 2 du terminal (plateforme + cookie MoodleSession + connexion), avec retour 'r' partout."""
    chosen_promo = cfg.get("last_promo") or ""
    chosen_filiere = cfg.get("last_filiere") or ""
    url = "" if force_change else (args.url or os.environ.get("UNCHK_URL") or "")
    session = "" if force_change else (args.session or os.environ.get("MOODLE_SESSION") or "")
    force_change_pf = force_change

    while True:
        if not url:
            print(f"{C_BLUE}{C_BOLD}Étape 1/4{C_RESET} : Ta plateforme Moodle UN-CHK")
            saved_url = cfg.get("last_url") or ""
            pf_step = "saved" if (saved_url and not force_change_pf) else "promo"
            force_change_pf = False

            while not url:
                if pf_step == "saved":
                    saved_lbl = " / ".join(x for x in (chosen_promo, chosen_filiere) if x)
                    lbl_txt = f" ({saved_lbl})" if saved_lbl else ""
                    print(f"  {C_GREEN}Plateforme mémorisée :{C_RESET} {C_BOLD}{saved_url}{C_RESET}{lbl_txt}")
                    ans_pf = input(
                        f"  {C_ORANGE}>{C_RESET} Appuie sur Entrée pour continuer, ou tape 'c' pour changer : "
                    ).strip().lower()
                    if ans_pf == "":
                        url = saved_url
                    elif ans_pf.startswith("https://") or ".unchk.sn" in ans_pf:
                        url = ans_pf
                    else:
                        pf_step = "promo"
                    continue

                if pf_step == "promo":
                    print(f"\n  {C_CYAN}Choisis ta promo :{C_RESET}")
                    for idx, pr in enumerate(UN_CHK_PROMOS, start=1):
                        print(f"    {C_GREEN}{idx}.{C_RESET} {pr['label']}")
                    back_p = ", 'r' retour" if saved_url else ""
                    p_raw = input(f"  {C_ORANGE}>{C_RESET} Promo [1{back_p}] : ").strip()
                    if saved_url and p_raw.lower() in ("r", "retour", "back"):
                        pf_step = "saved"
                        continue
                    if p_raw == "":
                        p_idx = 0
                    elif p_raw.isdigit() and 1 <= int(p_raw) <= len(UN_CHK_PROMOS):
                        p_idx = int(p_raw) - 1
                    else:
                        print(f"  {C_ORANGE}Choix non reconnu : tape un numéro entre 1 et {len(UN_CHK_PROMOS)}.{C_RESET}")
                        continue
                    chosen_promo = UN_CHK_PROMOS[p_idx]["id"]
                    pf_step = "filiere"
                    continue

                if pf_step == "filiere":
                    print(f"\n  {C_CYAN}Choisis ta filière :{C_RESET}")
                    for idx, fl in enumerate(UN_CHK_FILIERES, start=1):
                        print(f"    {C_GREEN}{idx:2d}.{C_RESET} {fl['label']}")
                    f_raw = input(f"  {C_ORANGE}>{C_RESET} Filière [1, 'r' retour] : ").strip()
                    if f_raw.lower() in ("r", "retour", "back"):
                        pf_step = "promo"
                        continue
                    if f_raw == "":
                        f_idx = 0
                    elif f_raw.isdigit() and 1 <= int(f_raw) <= len(UN_CHK_FILIERES):
                        f_idx = int(f_raw) - 1
                    else:
                        print(f"  {C_ORANGE}Choix non reconnu : tape un numéro entre 1 et {len(UN_CHK_FILIERES)}, ou 'r' pour retour.{C_RESET}")
                        continue
                    chosen_filiere = UN_CHK_FILIERES[f_idx]["id"]

                    resolved_pf = resolve_platform_for_selection(chosen_promo, chosen_filiere)
                    if resolved_pf["found"]:
                        url = resolved_pf["url"]
                        print(f"  {C_GREEN}✔ Plateforme détectée automatiquement :{C_RESET} {C_BOLD}{resolved_pf['name']}{C_RESET} {C_DIM}({url}){C_RESET}")
                    else:
                        pf_step = "custom_url"
                    continue

                if pf_step == "custom_url":
                    print(
                        f"  {C_ORANGE}Plateforme pas encore pré-enregistrée pour {chosen_promo} / {chosen_filiere}.{C_RESET}"
                    )
                    print(f"  {C_DIM}(ENT -> Formation -> Plateformes de formation -> lien vert, ex: https://xxxxx.unchk.sn){C_RESET}")
                    raw_url = input(f"  {C_ORANGE}>{C_RESET} Colle ton URL Moodle une seule fois (ou 'r' retour) : ").strip()
                    if raw_url.lower() in ("r", "retour", "back"):
                        pf_step = "filiere"
                        continue
                    if not raw_url:
                        print(f"  {C_ORANGE}Aucune URL saisie. Colle ton adresse Moodle ou tape 'r' pour revenir.{C_RESET}")
                        continue
                    url = raw_url
        if not url:
            print(f"{C_RED}Erreur : aucune URL saisie.{C_RESET}")
            sys.exit(1)

        if not session:
            print(f"\n{C_GREEN}{C_BOLD}Étape 2/4{C_RESET} : Cookie temporaire MoodleSession")
            print(f"  {C_DIM}(Sur ta page Moodle : Clic droit -> Inspecter [ou F12/Fn+F12] -> Application/Stockage -> Cookies -> MoodleSession){C_RESET}")
            print(f"  {C_DIM}(Colle avec clic droit ou Ctrl+V, des * s'affichent, Entrée pour valider, ou 'r' pour changer de plateforme){C_RESET}")
            session = _prompt_secret_stars(f"  {C_ORANGE}>{C_RESET} MoodleSession : ").strip()
            if session.lower() in ("r", "retour", "back") and (force_change or not args.url):
                url = ""
                session = ""
                force_change_pf = True
                print()
                continue
        if not session:
            print(f"{C_RED}Erreur : aucun cookie MoodleSession saisi.{C_RESET}")
            sys.exit(1)

        try:
            client = MoodleClient(url, session)
            print()
            with Spinner(f"Connexion à {client.base_url}", animate=animate):
                all_courses = client.connect_and_list_courses()
        except Exception as err:
            print(f"\n{C_RED}[ERREUR] {err}{C_RESET}")
            if args.url or args.session:
                sys.exit(1)
            url = ""
            session = ""
            force_change_pf = False
            print(f"  {C_DIM}Tu peux réessayer ou appuyer sur Ctrl+C pour quitter.{C_RESET}\n")
            continue

        detected_fil = detect_filiere_from_courses(all_courses)
        if detected_fil and chosen_filiere and detected_fil != chosen_filiere:
            print(
                f"  {C_CYAN}Info :{C_RESET} filière détectée sur ton compte : {C_BOLD}{detected_fil}{C_RESET} "
                f"{C_DIM}(même plateforme que {chosen_filiere}).{C_RESET}"
            )
            chosen_filiere = detected_fil
        elif detected_fil and not chosen_filiere:
            chosen_filiere = detected_fil

        remember_platform(client.base_url, client.site_name, promo=chosen_promo, filiere=chosen_filiere)
        if client.site_name:
            print(f"  {C_BLUE}Plateforme :{C_RESET} {C_BOLD}{client.site_name}{C_RESET} {C_DIM}({client.base_url}){C_RESET}")
        issue_url = build_github_platform_issue_url(client.base_url, client.site_name)
        if issue_url:
            print(
                f"  {C_DIM}Cette plateforme n'est pas encore dans le menu officiel. "
                f"Pour la proposer (optionnel) : {issue_url}{C_RESET}"
            )
        all_courses.sort(
            key=lambda c: (
                (c.get("coursecategory") or "").lower(),
                (c.get("fullname") or "").lower(),
            )
        )
        return client, all_courses


def run_cli(args):
    animate = not args.no_anim
    print_banner(animate=animate)

    # Vérification non bloquante des mises à jour GitHub et annonces Bitox en arrière-plan
    update_box = {"done": False, "data": None}
    def _bg_update_check():
        update_box["data"] = check_updates_and_announcements(timeout=3.5)
        update_box["done"] = True
    upd_thread = threading.Thread(target=_bg_update_check, daemon=True)
    upd_thread.start()

    cfg = load_local_config()
    client, all_courses = _cli_connect_flow(args, cfg, animate=animate, force_change=False)
    upd_thread.join(timeout=0.3)
    if update_box["done"] and update_box["data"]:
        _print_cli_updates_and_announcements(update_box["data"])

    default_out_str = cfg.get("last_output") or args.output
    interactive_out = (args.url is None and args.output == "./Cours_UNCHK")
    is_interactive_flow = (
        args.courses is None
        and not args.recordings
        and not args.recordings_only
        and args.watch is None
        and not args.list_only
    )
    try:
        preview_out = validate_output_dir(default_out_str)
    except ValueError:
        preview_out = Path("./Cours_UNCHK").resolve()

    if args.list_only:
        shown = filter_courses_by_semester(all_courses, args.semester) if args.semester else all_courses
        print_course_menu(shown, out_root=preview_out)
        return

    available_sems = list_available_semesters(all_courses)

    # État du parcours interactif (permet 'r' pour revenir à l'étape précédente et boucle finale sans quitter)
    include_recordings = args.recordings or args.recordings_only
    recordings_only = args.recordings_only
    watch_minutes = args.watch
    pick_videos_interactive = False
    visible_courses = list(all_courses)
    chosen = []
    allowed_sections = None
    out_root = preview_out
    last_run_kind = ""       # "sync" | "videos" | "watch"
    last_video_jobs = []
    last_paused = False
    last_errors = []

    step = "action" if is_interactive_flow else "semester"

    while True:
        if step == "action":
            include_recordings = False
            recordings_only = False
            watch_minutes = None
            pick_videos_interactive = False
            allowed_sections = None
            cfg_now = load_local_config()
            saved_pj = cfg_now.get("paused_job")
            if saved_pj and saved_pj.get("base_url") and saved_pj["base_url"].rstrip("/") != client.base_url.rstrip("/"):
                saved_pj = None
            print(f"\n{C_ORANGE}{C_BOLD}Étape 3/4{C_RESET} : Que veux-tu faire ?")
            if saved_pj:
                pct_s = f" ({saved_pj['percent']} %)" if saved_pj.get("percent", 0) > 0 else ""
                print(
                    f"  {C_ORANGE}{C_BOLD}0. Reprendre la sauvegarde en pause :{C_RESET} "
                    f"{saved_pj.get('label') or 'Tâche précédente'}{pct_s} {C_DIM}('x' pour ignorer){C_RESET}"
                )
            print(f"  {C_GREEN}1.{C_RESET} Mes cours uniquement {C_DIM}(supports PDF, livres hors-ligne, exercices){C_RESET}")
            print(f"  {C_GREEN}2.{C_RESET} Mes vidéos de TD BigBlueButton {C_DIM}(choisir séance par séance, ex: celle d'hier){C_RESET}")
            print(f"  {C_GREEN}3.{C_RESET} Cours + Vidéos {C_DIM}(tout télécharger d'un coup){C_RESET}")
            print(f"  {C_GREEN}4.{C_RESET} Mode veille vidéo {C_DIM}(surveille tes salles tant que le PC reste allumé et télécharge chaque nouvelle vidéo auto){C_RESET}")
            print(f"  {C_DIM}r. Changer de plateforme   |   s. Signaler un bug   |   q. Quitter{C_RESET}")
            ans = input(f"  {C_ORANGE}>{C_RESET} Ton choix [1] : ").strip().lower()
            if ans in ("q", "quit", "quitter", "exit"):
                break
            if ans in ("s", "bug", "signaler"):
                _prompt_cli_bug_report(cfg_now, base_url=client.base_url, action_label="Menu principal", errors=last_errors)
                continue
            if ans == "x" and saved_pj:
                clear_paused_job()
                print(f"  {C_DIM}Reprise mémorisée effacée.{C_RESET}")
                continue
            if ans in ("0", "reprendre", "resume") and saved_pj:
                courses_by_id = {c["id"]: c for c in all_courses}
                try:
                    out_root = validate_output_dir(saved_pj["output_dir"])
                except ValueError:
                    out_root = preview_out
                preview_out = out_root
                default_out_str = str(out_root)
                if saved_pj["kind"] == "download":
                    chosen = [courses_by_id[cid] for cid in saved_pj.get("course_ids", []) if cid in courses_by_id]
                    if not chosen:
                        print(f"  {C_ORANGE}Cours introuvables dans cette session.{C_RESET}")
                        clear_paused_job()
                        continue
                    include_recordings = bool(saved_pj.get("include_recordings", False))
                    allowed_sections = set(saved_pj["section_numbers"]) if (saved_pj.get("section_numbers") and len(chosen) == 1) else None
                    step = "run"
                    continue
                # kind == "videos" : rescanne les cours concernés pour récupérer les métadonnées fraîches
                req_keys = set(saved_pj.get("recording_keys") or [])
                scan_courses = [courses_by_id[cid] for cid in saved_pj.get("course_ids", []) if cid in courses_by_id]
                rescan = []
                with Spinner(f"Préparation de la reprise ({len(scan_courses)} cours)", animate=animate):
                    for sc in scan_courses:
                        try:
                            rescan.extend(list_course_bbb_recordings(client, sc, out_root))
                        except Exception:
                            pass
                by_c = {}
                for r in rescan:
                    if r["key"] in req_keys and r["course_id"] in courses_by_id:
                        by_c.setdefault(r["course_id"], []).append(r)
                jobs_r = [(courses_by_id[cid], recs) for cid, recs in by_c.items()]
                if not jobs_r:
                    print(f"  {C_ORANGE}Impossible de retrouver les vidéos en pause sur Moodle.{C_RESET}")
                    clear_paused_job()
                    continue
                res_status, picked_out, raw_errs = _execute_picked_videos_cli(
                    client, jobs_r, out_root, bool(saved_pj.get("include_chat", True)), animate,
                    force_redownload=bool(saved_pj.get("force_redownload", False)),
                )
                out_root = picked_out
                last_run_kind = "videos"
                last_video_jobs = jobs_r
                last_paused = (res_status == "paused")
                last_errors = raw_errs
                step = "after"
                continue
            if ans in ("r", "retour", "back"):
                print()
                cfg = load_local_config()
                client, all_courses = _cli_connect_flow(args, cfg, animate=animate, force_change=True)
                available_sems = list_available_semesters(all_courses)
                visible_courses = list(all_courses)
                continue
            if ans in ("", "1", "c", "cours"):
                pass
            elif ans in ("2", "v", "video", "vidéo", "videos"):
                pick_videos_interactive = True
            elif ans in ("3", "o", "oui", "both", "tout"):
                include_recordings = True
            elif ans in ("4", "w", "watch", "veille"):
                raw_int = input(
                    f"  {C_ORANGE}>{C_RESET} Intervalle de vérification en minutes [{WATCH_DEFAULT_MINUTES}] (ou 'r' pour retour) : "
                ).strip().lower()
                if raw_int in ("r", "retour", "back"):
                    continue
                watch_minutes = int(raw_int) if raw_int.isdigit() else WATCH_DEFAULT_MINUTES
            else:
                print(f"  {C_ORANGE}Choix non reconnu : tape 1, 2, 3, 4, r (retour), s (bug) ou q (quitter).{C_RESET}")
                continue
            step = "semester"
            continue

        if step == "semester":
            visible_courses = list(all_courses)
            if args.semester:
                visible_courses = filter_courses_by_semester(visible_courses, args.semester)
                print(f"  {C_CYAN}Filtre semestre appliqué :{C_RESET} {args.semester} ({len(visible_courses)} cours)")
            elif is_interactive_flow and len(available_sems) > 1:
                print(f"\n  {C_CYAN}Semestres détectés :{C_RESET} {', '.join(available_sems)} (en cours : {available_sems[-1]})")
                sem_choice = input(
                    f"  {C_ORANGE}>{C_RESET} Semestre à afficher [current / all / {' / '.join(available_sems)}] (défaut: current, 'r' retour) : "
                ).strip()
                if sem_choice.lower() in ("r", "retour", "back"):
                    step = "action"
                    continue
                visible_courses = filter_courses_by_semester(visible_courses, sem_choice or "current")
            step = "courses"
            continue

        if step == "courses":
            print_course_menu(visible_courses, out_root=preview_out)
            if args.courses is not None:
                selection_expr = args.courses
            else:
                if pick_videos_interactive:
                    step4_title = "Dans quels cours chercher tes vidéos de TD ?"
                elif watch_minutes is not None:
                    step4_title = "Quels cours surveiller en mode veille ?"
                elif include_recordings:
                    step4_title = "Choisis les cours (+ vidéos) à télécharger :"
                else:
                    step4_title = "Choisis les cours à télécharger :"
                print(f"{C_ORANGE}{C_BOLD}Étape 4/4{C_RESET} : {step4_title}")
                print(f"  {C_GREEN}*{C_RESET} Entrée ou {C_BOLD}all{C_RESET}      : tous les cours affichés")
                print(f"  {C_GREEN}*{C_RESET} Ex: {C_BOLD}1,3,5-12{C_RESET}       : uniquement ces numéros")
                print(f"  {C_GREEN}*{C_RESET} Ex: {C_BOLD}/Cybersécurité{C_RESET} : filtrer par mot-clé (UE ou titre)")
                if is_interactive_flow:
                    print(f"  {C_GREEN}*{C_RESET} {C_BOLD}r{C_RESET}                  : revenir à l'étape précédente")
                selection_expr = input(f"  {C_ORANGE}>{C_RESET} Ton choix [all] : ").strip()
                if is_interactive_flow and selection_expr.lower() in ("r", "retour", "back"):
                    step = "semester" if len(available_sems) > 1 else "action"
                    continue

            chosen = parse_selection(selection_expr, visible_courses)
            if not chosen:
                print(f"{C_ORANGE}Aucun cours ne correspond à ta sélection.{C_RESET}")
                if not is_interactive_flow:
                    sys.exit(0)
                continue

            if pick_videos_interactive:
                res_status, picked_out, video_jobs, raw_errs = run_pick_videos_cli(
                    client,
                    chosen,
                    preview_out=preview_out,
                    default_out_str=default_out_str,
                    interactive_out=interactive_out,
                    include_chat=not args.no_chat,
                    animate=animate,
                    allow_back=is_interactive_flow,
                )
                if res_status == "back":
                    continue
                out_root = picked_out
                preview_out = out_root
                default_out_str = str(out_root)
                last_run_kind = "videos" if video_jobs else ""
                last_video_jobs = video_jobs
                last_paused = (res_status == "paused")
                last_errors = raw_errs
                if not is_interactive_flow:
                    return
                step = "after"
                continue

            allowed_sections = None
            if is_interactive_flow and watch_minutes is None and len(chosen) == 1:
                sec_res = _prompt_course_sections_cli(client, chosen[0], preview_out, animate=animate)
                if sec_res == "back":
                    continue
                allowed_sections = sec_res

            step = "folder"
            continue

        if step == "folder":
            chosen_out = _prompt_output_dir_cli(
                default_out_str, interactive=interactive_out, allow_back=is_interactive_flow
            )
            if chosen_out is None:
                step = "courses"
                continue
            out_root = chosen_out
            preview_out = out_root
            default_out_str = str(out_root)
            step = "run"
            continue

        if step == "run":
            if watch_minutes is not None:
                run_watch_cli(
                    client,
                    chosen,
                    out_root,
                    interval_min=watch_minutes,
                    include_chat=not args.no_chat,
                    animate=animate,
                )
                last_run_kind = "watch"
                last_paused = False
                last_errors = []
                if not is_interactive_flow:
                    return
                step = "after"
                continue

            mode_label = "vidéos BigBlueButton" if recordings_only else ("cours + vidéos" if include_recordings else "cours")
            print(f"\n{C_BLUE}{C_BOLD}Téléchargement ({mode_label}) pour {len(chosen)} cours{C_RESET} → {C_DIM}{out_root}{C_RESET}\n")

            t0 = time.time()
            all_stats = []
            cancel_event = threading.Event()
            paused = False
            use_chap_unit = bool(allowed_sections) and len(chosen) == 1
            progress = TerminalProgress(
                len(allowed_sections) if use_chap_unit else len(chosen),
                animate=animate,
                unit_label="chapitres" if use_chap_unit else "cours",
            )
            progress.start()

            default_max = 2 if include_recordings else 8
            workers = max(1, min(args.workers, default_max))
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
            try:
                futs = [
                    ex.submit(
                        sync_course,
                        client,
                        c,
                        out_root,
                        not args.no_inline_images,
                        progress.course_started,
                        progress.file_progress,
                        progress.course_finished,
                        include_recordings,
                        recordings_only,
                        not args.no_chat,
                        progress.video_progress,
                        cancel_event,
                        allowed_sections,
                        None,
                        progress.section_finished if use_chap_unit else None,
                    )
                    for c in chosen
                ]
                for fut in concurrent.futures.as_completed(futs):
                    try:
                        all_stats.append(fut.result())
                    except Exception as err:
                        all_stats.append({"downloaded": 0, "skipped": 0, "videos_downloaded": 0, "bytes": 0, "errors": [str(err)]})
            except KeyboardInterrupt:
                paused = True
                cancel_event.set()
                for fut in futs:
                    try:
                        all_stats.append(fut.result(timeout=5))
                    except Exception:
                        pass
            finally:
                ex.shutdown(wait=False, cancel_futures=True)
                tot_dl_now = sum(s.get("downloaded", 0) for s in all_stats)
                tot_skip_now = sum(s.get("skipped", 0) for s in all_stats)
                tot_err_now = sum(len(s.get("errors", [])) for s in all_stats)
                failed_stop = (not paused) and (tot_err_now > 0) and (tot_dl_now == 0) and (tot_skip_now == 0)
                progress.stop(paused=paused, failed=failed_stop)

            elapsed = time.time() - t0
            tot_dl = sum(s.get("downloaded", 0) for s in all_stats)
            tot_vids = sum(s.get("videos_downloaded", 0) for s in all_stats)
            tot_skip = sum(s.get("skipped", 0) for s in all_stats)
            tot_mb = sum(s.get("bytes", 0) for s in all_stats) / (1024 * 1024)
            raw_errors = [e for s in all_stats for e in s.get("errors", [])]
            tot_err = len(raw_errors)

            sep = f"{C_BLUE}{'=' * 20}{C_GREEN}{'=' * 22}{C_ORANGE}{'=' * 20}{C_RESET}"
            print(f"\n{sep}")
            if paused:
                print(f"  {C_ORANGE}{C_BOLD}Téléchargement mis en pause après {elapsed:.1f}s{C_RESET}")
                print(f"  {C_DIM}Les fichiers partiels (.part) sont conservés pour reprendre exactement ici.{C_RESET}")
            elif tot_err and tot_dl == 0 and tot_skip == 0:
                print(f"  {C_RED}{C_BOLD}Interrompu par une erreur après {elapsed:.1f}s{C_RESET}")
                print(f"  {C_DIM}Les fichiers partiels (.part) sont conservés pour reprendre exactement ici.{C_RESET}")
            elif tot_err:
                print(f"  {C_ORANGE}{C_BOLD}Terminé avec {tot_err} erreur(s) en {elapsed:.1f}s{C_RESET}")
            else:
                print(f"  {C_GREEN}{C_BOLD}✔  TERMINÉ en {elapsed:.1f}s !{C_RESET}")
            print(f"  {C_BLUE}•{C_RESET} Nouveaux fichiers téléchargés : {C_BOLD}{tot_dl}{C_RESET} ({tot_mb:.2f} Mo)")
            if include_recordings:
                print(f"  {C_BLUE}•{C_RESET} Vidéos BigBlueButton          : {C_BOLD}{tot_vids}{C_RESET}")
            print(f"  {C_BLUE}•{C_RESET} Fichiers déjà à jour (ignorés): {tot_skip}")
            print(f"  {C_BLUE}•{C_RESET} Erreurs                       : {C_RED if tot_err else C_GREEN}{tot_err}{C_RESET}")
            print(f"  {C_BLUE}•{C_RESET} Dossier                       : {C_ORANGE}{out_root}{C_RESET}")
            print(sep)
            _print_friendly_errors_cli(raw_errors)

            if paused or tot_err:
                lbl_c = html_lib.unescape(chosen[0].get("fullname") or "Cours") if len(chosen) == 1 else f"{len(chosen)} cours"
                save_paused_job(
                    {
                        "kind": "download",
                        "label": lbl_c,
                        "base_url": client.base_url,
                        "output_dir": str(out_root),
                        "course_ids": [c["id"] for c in chosen],
                        "section_numbers": sorted(allowed_sections) if allowed_sections else [],
                        "include_recordings": include_recordings,
                        "inline_images": not args.no_inline_images,
                        "include_chat": not args.no_chat,
                        "percent": round(progress._last_pct, 1),
                        "saved_at": time.strftime("%Y-%m-%d %H:%M"),
                    }
                )
            else:
                clear_paused_job()

            last_run_kind = "sync"
            last_paused = paused
            last_errors = raw_errors

            if not is_interactive_flow:
                break
            step = "after"
            continue

        if step == "after":
            can_resume = (last_paused or bool(last_errors)) and (
                (last_run_kind == "videos" and bool(last_video_jobs))
                or (last_run_kind == "sync" and bool(chosen))
            )
            print(f"\n{C_BLUE}{C_BOLD}Que veux-tu faire maintenant ?{C_RESET}")
            if can_resume:
                print(f"  {C_GREEN}1.{C_RESET} {C_BOLD}Reprendre le téléchargement{C_RESET} {C_DIM}(repart directement là où il s'est arrêté){C_RESET}")
                print(f"  {C_GREEN}2.{C_RESET} Faire autre chose {C_DIM}(sans retaper ton cookie MoodleSession){C_RESET}")
                print(f"  {C_GREEN}3.{C_RESET} Ouvrir le dossier dans l'explorateur {C_DIM}({out_root}){C_RESET}")
                print(f"  {C_GREEN}4.{C_RESET} Passer en mode veille vidéo sur les cours sélectionnés")
                print(f"  {C_GREEN}5.{C_RESET} Quitter proprement")
                if last_errors:
                    print(f"  {C_CYAN}d.{C_RESET} Voir les détails techniques de l'erreur")
                print(f"  {C_ORANGE}s.{C_RESET} Signaler un bug à Bitox (WhatsApp / Email)")
                post = input(f"  {C_ORANGE}>{C_RESET} Ton choix [1] : ").strip().lower()
                if post in ("s", "bug", "signaler"):
                    _prompt_cli_bug_report(
                        load_local_config(),
                        base_url=client.base_url,
                        action_label="Vidéos de TD" if last_run_kind == "videos" else "Téléchargement cours",
                        errors=last_errors,
                    )
                    continue
                if post in ("", "1", "reprendre", "resume", "continuer"):
                    if last_run_kind == "videos":
                        res_status, picked_out, raw_errs = _execute_picked_videos_cli(
                            client, last_video_jobs, out_root, not args.no_chat, animate
                        )
                        out_root = picked_out
                        last_paused = (res_status == "paused")
                        last_errors = raw_errs
                    else:
                        step = "run"
                    continue
                if post in ("2", "a", "autre"):
                    step = "action"
                    continue
                if post in ("3", "o", "ouvrir"):
                    try:
                        open_folder_in_os(out_root)
                        print(f"  {C_GREEN}✔  Dossier ouvert :{C_RESET} {out_root}")
                    except Exception as err:
                        print(f"  {C_RED}Impossible d'ouvrir le dossier :{C_RESET} {err}")
                    continue
                if post in ("4", "w", "veille"):
                    watch_minutes = WATCH_DEFAULT_MINUTES
                    step = "run" if chosen else "action"
                    continue
                if post in ("5", "q", "quit", "quitter", "exit"):
                    break
                if post in ("d", "detail", "details", "détail", "détails") and last_errors:
                    print(f"\n{C_RED}{C_BOLD}Détails techniques :{C_RESET}")
                    for e in last_errors:
                        print(f"  - {e}")
                    continue
                print(f"  {C_DIM}Choix non reconnu, tape 1, 2, 3, 4, 5{', ou d' if last_errors else ''}.{C_RESET}")
            else:
                print(f"  {C_GREEN}1.{C_RESET} Faire autre chose {C_DIM}(sans retaper ton cookie MoodleSession){C_RESET}")
                print(f"  {C_GREEN}2.{C_RESET} Ouvrir le dossier dans l'explorateur {C_DIM}({out_root}){C_RESET}")
                print(f"  {C_GREEN}3.{C_RESET} Passer en mode veille vidéo sur les cours sélectionnés")
                print(f"  {C_GREEN}4.{C_RESET} Quitter proprement")
                print(f"  {C_ORANGE}s.{C_RESET} Signaler un bug à Bitox (WhatsApp / Email)")
                post = input(f"  {C_ORANGE}>{C_RESET} Ton choix [1] : ").strip().lower()
                if post in ("s", "bug", "signaler"):
                    _prompt_cli_bug_report(
                        load_local_config(),
                        base_url=client.base_url,
                        action_label="Fin de session",
                        errors=last_errors,
                    )
                elif post in ("", "1", "a", "autre"):
                    step = "action"
                elif post in ("2", "o", "ouvrir"):
                    try:
                        open_folder_in_os(out_root)
                        print(f"  {C_GREEN}✔  Dossier ouvert :{C_RESET} {out_root}")
                    except Exception as err:
                        print(f"  {C_RED}Impossible d'ouvrir le dossier :{C_RESET} {err}")
                elif post in ("3", "w", "veille"):
                    watch_minutes = WATCH_DEFAULT_MINUTES
                    step = "run" if chosen else "action"
                elif post in ("4", "q", "quit", "quitter", "exit"):
                    break
                else:
                    print(f"  {C_DIM}Choix non reconnu, tape 1, 2, 3 ou 4.{C_RESET}")

    print(
        f"\n{C_DIM}Conseil sécurité : déconnecte-toi / reconnecte-toi sur Moodle pour renouveler ta session.{C_RESET}\n"
    )


def main():
    args = build_parser().parse_args()

    # Si lancé via le .exe Windows sans arguments explicites -> ouvre l'interface graphique directement !
    is_frozen = getattr(sys, "frozen", False)
    want_gui = args.gui or (is_frozen and not args.cli and not args.url and not args.list_only)

    if want_gui:
        import web_ui
        web_ui.launch_gui(port=args.port, default_output=args.output)
    else:
        run_cli(args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print(f"\n{C_ORANGE}Interruption par l'utilisateur.{C_RESET}")
        sys.exit(130)
