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
import getpass
import html as html_lib
import ipaddress
import json
import mimetypes
import os
import re
import socket
import ssl
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

__version__ = "2.1.0"

MAX_WIN_PATH = 240
MAX_DOWNLOAD_BYTES = 150 * 1024 * 1024  # 150 Mo max par fichier (anti-DoS RAM)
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
            print(f"  {C_GREEN}✔{C_RESET} {self.message}")
        else:
            print(f"  {C_RED}✖{C_RESET} {self.message}")


class TerminalProgress:
    """Barre de progression dynamique temps réel aux couleurs UN-CHK."""

    FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")

    def __init__(self, total_courses: int, animate: bool = True):
        self.total = max(1, total_courses)
        self.done = 0
        self.downloaded = 0
        self.skipped = 0
        self.bytes_total = 0
        self.active = set()
        self.animate = animate and USE_COLOR
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._tick = 0

    def start(self):
        if self.animate:
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=0.5)
            sys.stdout.write("\r" + " " * 110 + "\r")
            sys.stdout.flush()

    def course_started(self, name: str):
        with self._lock:
            self.active.add(name)

    def file_progress(self, downloaded_delta: int = 0, skipped_delta: int = 0, bytes_delta: int = 0):
        with self._lock:
            self.downloaded += downloaded_delta
            self.skipped += skipped_delta
            self.bytes_total += bytes_delta

    def course_finished(self, stats: dict):
        with self._lock:
            self.active.discard(stats["course"])
            self.done += 1
            mb = stats["bytes"] / (1024 * 1024)
            err_n = len(stats["errors"])
            err_txt = f" {C_RED}({err_n} err){C_RESET}" if err_n else ""
            if self.animate:
                sys.stdout.write("\r" + " " * 110 + "\r")
            print(
                f"  {C_GREEN}✔{C_RESET} {C_BOLD}{stats['course']}{C_RESET} "
                f"{C_DIM}: {stats['downloaded']} nouveaux, {stats['skipped']} déjà présents ({mb:.2f} Mo){C_RESET}{err_txt}",
                flush=True,
            )

    def _render_line(self) -> str:
        pct = int((self.done / self.total) * 100)
        bar_w = 22
        filled = int((pct / 100) * bar_w)
        # Barre tricolore UN-CHK
        bar_parts = []
        for i in range(bar_w):
            if i < filled:
                col = C_BLUE if i < bar_w // 3 else (C_GREEN if i < (2 * bar_w) // 3 else C_ORANGE)
                bar_parts.append(f"{col}█")
            else:
                bar_parts.append(f"{C_DIM}░")
        bar = "".join(bar_parts) + C_RESET
        frame = self.FRAMES[self._tick % len(self.FRAMES)]
        mb = self.bytes_total / (1024 * 1024)
        cur = next(iter(self.active), "")
        if len(cur) > 26:
            cur = cur[:23] + "..."
        cur_txt = f" | {C_ORANGE}{cur}{C_RESET}" if cur else ""
        return (
            f"\r  {C_BLUE}{frame}{C_RESET} [{bar}] {C_BOLD}{pct:3d}%{C_RESET} "
            f"| {C_GREEN}{self.done}/{self.total} cours{C_RESET} "
            f"| {self.downloaded} fichiers ({mb:.1f} Mo){cur_txt}   "
        )

    def _loop(self):
        while not self._stop.is_set():
            with self._lock:
                self._tick += 1
                line = self._render_line()
            sys.stdout.write(line)
            sys.stdout.flush()
            time.sleep(0.1)


# ------------------------- Client Moodle -------------------------

class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse les redirections vers HTTP non chiffré ou vers une IP locale/privée (anti-SSRF)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        abs_url = urllib.parse.urljoin(req.full_url, newurl)
        validate_remote_url(abs_url)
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

    def fetch_text(self, url: str, data: bytes = None, headers: dict = None, retries: int = 3):
        body, final_url, ct, cd = self.fetch_bytes(url, data=data, headers=headers, retries=retries)
        return body.decode("utf-8", errors="replace"), final_url, ct, cd

    def connect_and_list_courses(self):
        """Vérifie la session et renvoie la liste des cours inscrits."""
        html, final_url, _, _ = self.fetch_text(f"{self.base_url}/my/courses.php", retries=2)
        if "login/index.php" in final_url or "login/index.php" in html[:2500]:
            raise RuntimeError(
                "Session invalide ou expirée (redirection vers la page de connexion). "
                "Vérifie que tu es connecté sur ta plateforme Moodle et recopie le cookie MoodleSession."
            )

        m_sess = re.search(r'"sesskey":"([^"]+)"', html) or re.search(
            r'sesskey=([A-Za-z0-9]+)', html
        )
        if not m_sess:
            raise RuntimeError("Impossible de trouver la clé de session Moodle (sesskey).")
        self.sesskey = m_sess.group(1)

        ajax_url = (
            f"{self.base_url}/lib/ajax/service.php?"
            f"sesskey={self.sesskey}&info=core_course_get_enrolled_courses_by_timeline_classification"
        )
        payload = json.dumps(
            [
                {
                    "index": 0,
                    "methodname": "core_course_get_enrolled_courses_by_timeline_classification",
                    "args": {
                        "offset": 0,
                        "limit": 200,
                        "classification": "all",
                        "sort": "fullname",
                        "customfieldname": "",
                        "customfieldvalue": "",
                    },
                }
            ]
        ).encode("utf-8")
        resp_text, _, _, _ = self.fetch_text(
            ajax_url, data=payload, headers={"Content-Type": "application/json"}
        )
        arr = json.loads(resp_text)
        if not arr or arr[0].get("error"):
            raise RuntimeError(f"Erreur API Moodle lors du listage des cours : {arr}")
        return arr[0]["data"]["courses"]

    def get_course_state(self, course_id: int):
        """Récupère les sections et modules d'un cours via core_courseformat_get_state."""
        ajax_url = (
            f"{self.base_url}/lib/ajax/service.php?"
            f"sesskey={self.sesskey}&info=core_courseformat_get_state"
        )
        payload = json.dumps(
            [
                {
                    "index": 0,
                    "methodname": "core_courseformat_get_state",
                    "args": {"courseid": int(course_id)},
                }
            ]
        ).encode("utf-8")
        resp_text, _, _, _ = self.fetch_text(
            ajax_url, data=payload, headers={"Content-Type": "application/json"}
        )
        arr = json.loads(resp_text)
        if not arr or arr[0].get("error"):
            raise RuntimeError(f"Erreur lecture structure cours {course_id}: {arr}")
        state = json.loads(arr[0]["data"])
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


def validate_output_dir(raw_path: str) -> Path:
    """Valide le dossier de destination (interdit les chemins UNC réseau et caractères nuls)."""
    clean = (raw_path or "").strip()
    if not clean or "\x00" in clean:
        raise ValueError("Chemin de destination invalide.")
    if clean.startswith("\\\\") or clean.startswith("//"):
        raise ValueError("Les chemins réseau UNC sont interdits.")
    return Path(clean).expanduser().resolve()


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


# ------------------------- Orchestration d'un cours -------------------------

def sync_course(
    client: MoodleClient,
    course: dict,
    out_root: Path,
    inline_images: bool = True,
    on_start=None,
    on_file=None,
    on_done=None,
):
    cid = course["id"]
    ue_raw = html_lib.unescape(course.get("coursecategory") or "Autres_Cours")
    cname_raw = html_lib.unescape(course.get("fullname") or f"Cours_{cid}")
    ue_folder = sanitize_name(ue_raw, max_len=55)
    course_folder = sanitize_name(cname_raw, max_len=60)

    if on_start:
        on_start(course_folder)

    course_dir = out_root / ue_folder / course_folder
    course_dir.mkdir(parents=True, exist_ok=True)

    stats = {
        "cid": cid,
        "ue": ue_folder,
        "course": course_folder,
        "downloaded": 0,
        "skipped": 0,
        "bytes": 0,
        "sections": 0,
        "quizzes": 0,
        "errors": [],
    }

    sections = client.get_course_state(cid)
    index_lines = [
        f"# {cname_raw}",
        "",
        f"- **UE :** {ue_raw}",
        f"- **Lien Moodle :** {client.base_url}/course/view.php?id={cid}",
    ]
    for sec in sections:
        for cm in sec["cms"]:
            if cm["module"] == "bigbluebuttonbn" and cm.get("url"):
                index_lines.append(
                    f"- **Salle de TD (BigBlueButton) :** [{html_lib.unescape(cm['name'])}]({cm['url']})"
                )

    index_lines.extend(["", "## Contenu téléchargé (classé par chapitre / objectif)", ""])
    quiz_lines = []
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

        sec_dir = course_dir / sec_folder_name
        sec_saved = []
        sec_urls = []

        for cm in dl_cms:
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

    if quiz_lines:
        index_lines.extend(["## Quiz & tests en ligne (Moodle)", ""])
        index_lines.extend(quiz_lines)
        index_lines.append("")

    (course_dir / "Index_du_cours.md").write_text("\n".join(index_lines), encoding="utf-8")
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


def print_course_menu(courses: list):
    print(f"\n{C_BOLD}{C_BLUE}Cours trouvés ({len(courses)}) :{C_RESET}\n")
    current_ue = None
    for idx, c in enumerate(courses, start=1):
        ue = html_lib.unescape(c.get("coursecategory") or "Sans UE")
        name = html_lib.unescape(c.get("fullname") or "")
        if ue != current_ue:
            current_ue = ue
            print(f"  {C_ORANGE}{C_BOLD}[{ue}]{C_RESET}")
        print(f"    {C_GREEN}{idx:2d}.{C_RESET} {name} {C_DIM}(id={c['id']}){C_RESET}")
    print()


# ------------------------- Point d'entrée CLI / GUI -------------------------

def build_parser():
    p = argparse.ArgumentParser(
        prog="unchk_offline.py",
        description="Télécharge et organise hors-ligne tes cours Moodle UN-CHK (Terminal animé ou Interface graphique locale).",
    )
    p.add_argument("--gui", action="store_true", help="Ouvre l'interface graphique moderne dans ton navigateur local")
    p.add_argument("--cli", action="store_true", help="Force le mode terminal (utile avec la version .exe)")
    p.add_argument("--port", type=int, default=8765, help="Port local pour --gui (défaut : 8765)")
    p.add_argument("-u", "--url", help="URL de ta plateforme Moodle (ex: https://istne0fgp135.unchk.sn)")
    p.add_argument("-s", "--session", help="Cookie MoodleSession (préférer la saisie interactive ou MOODLE_SESSION)")
    p.add_argument("-o", "--output", default="./Cours_UNCHK", help="Dossier de destination (défaut : ./Cours_UNCHK)")
    p.add_argument("-c", "--courses", help="Sélection : 'all', numéros '1,3,5-10', ou '/motcle'")
    p.add_argument("-w", "--workers", type=int, default=4, help="Cours téléchargés en parallèle (défaut : 4)")
    p.add_argument("--list-only", action="store_true", help="Affiche seulement tes UE et cours sans télécharger")
    p.add_argument("--no-inline-images", action="store_true", help="Ne pas embarquer les images dans les livres .html")
    p.add_argument("--no-anim", action="store_true", help="Désactive les animations du terminal")
    p.add_argument("--version", action="version", version=f"unchk-offline {__version__}")
    return p


def run_cli(args):
    animate = not args.no_anim
    print_banner(animate=animate)

    # 1. URL de la plateforme
    url = args.url or os.environ.get("UNCHK_URL")
    if not url:
        print(f"{C_BLUE}{C_BOLD}Étape 1/3{C_RESET} : Adresse de ta plateforme Moodle UN-CHK")
        print(f"  {C_DIM}(ENT -> Formation -> Plateformes de formation -> lien vert, ex: https://istne0fgp135.unchk.sn){C_RESET}")
        url = input(f"  {C_ORANGE}>{C_RESET} URL Moodle : ").strip()
    if not url:
        print(f"{C_RED}Erreur : aucune URL saisie.{C_RESET}")
        sys.exit(1)

    # 2. Cookie MoodleSession (masqué)
    session = args.session or os.environ.get("MOODLE_SESSION")
    if not session:
        print(f"\n{C_GREEN}{C_BOLD}Étape 2/3{C_RESET} : Cookie temporaire MoodleSession")
        print(f"  {C_DIM}(Sur ta page Moodle : Clic droit -> Inspecter [ou F12/Fn+F12] -> Application/Stockage -> Cookies -> MoodleSession){C_RESET}")
        session = getpass.getpass(f"  {C_ORANGE}>{C_RESET} MoodleSession : ").strip()
    if not session:
        print(f"{C_RED}Erreur : aucun cookie MoodleSession saisi.{C_RESET}")
        sys.exit(1)

    # 3. Connexion & récupération de la liste des cours
    try:
        client = MoodleClient(url, session)
        print()
        with Spinner(f"Connexion à {client.base_url} et récupération des cours", animate=animate):
            courses = client.connect_and_list_courses()
    except Exception as err:
        print(f"\n{C_RED}[ERREUR] {err}{C_RESET}")
        sys.exit(1)

    courses.sort(
        key=lambda c: (
            (c.get("coursecategory") or "").lower(),
            (c.get("fullname") or "").lower(),
        )
    )
    print_course_menu(courses)

    if args.list_only:
        return

    # 4. Sélection des cours
    if args.courses is not None:
        selection_expr = args.courses
    else:
        print(f"{C_ORANGE}{C_BOLD}Étape 3/3{C_RESET} : Choisis les cours à télécharger :")
        print(f"  {C_GREEN}*{C_RESET} Entrée ou {C_BOLD}all{C_RESET}      : télécharger TOUS les cours")
        print(f"  {C_GREEN}*{C_RESET} Ex: {C_BOLD}1,3,5-12{C_RESET}       : télécharger uniquement ces numéros")
        print(f"  {C_GREEN}*{C_RESET} Ex: {C_BOLD}/Cybersécurité{C_RESET} : filtrer par mot-clé (UE ou titre)")
        selection_expr = input(f"  {C_ORANGE}>{C_RESET} Ton choix [all] : ").strip()

    chosen = parse_selection(selection_expr, courses)
    if not chosen:
        print(f"{C_ORANGE}Aucun cours ne correspond à ta sélection. Arrêt.{C_RESET}")
        sys.exit(0)

    if args.url is None and args.output == "./Cours_UNCHK":
        custom_out = input(f"  {C_ORANGE}>{C_RESET} Dossier de destination [{args.output}] : ").strip()
        if custom_out:
            args.output = custom_out

    try:
        out_root = validate_output_dir(args.output)
    except ValueError as err:
        print(f"{C_RED}Erreur : {err}{C_RESET}")
        sys.exit(1)
    out_root.mkdir(parents=True, exist_ok=True)

    print(f"\n{C_BLUE}{C_BOLD}Téléchargement de {len(chosen)} cours{C_RESET} → {C_DIM}{out_root}{C_RESET}\n")

    t0 = time.time()
    all_stats = []
    progress = TerminalProgress(len(chosen), animate=animate)
    progress.start()

    workers = max(1, min(args.workers, 8))
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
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
                )
                for c in chosen
            ]
            for fut in concurrent.futures.as_completed(futs):
                try:
                    all_stats.append(fut.result())
                except Exception as err:
                    print(f"  {C_RED}✖ Erreur cours :{C_RESET} {err}", flush=True)
    finally:
        progress.stop()

    elapsed = time.time() - t0
    tot_dl = sum(s["downloaded"] for s in all_stats)
    tot_skip = sum(s["skipped"] for s in all_stats)
    tot_mb = sum(s["bytes"] for s in all_stats) / (1024 * 1024)
    tot_err = sum(len(s["errors"]) for s in all_stats)

    sep = f"{C_BLUE}{'=' * 20}{C_GREEN}{'=' * 22}{C_ORANGE}{'=' * 20}{C_RESET}"
    print(f"\n{sep}")
    print(f"  {C_GREEN}{C_BOLD}✔ TERMINÉ en {elapsed:.1f}s !{C_RESET}")
    print(f"  {C_BLUE}•{C_RESET} Nouveaux fichiers téléchargés : {C_BOLD}{tot_dl}{C_RESET} ({tot_mb:.2f} Mo)")
    print(f"  {C_BLUE}•{C_RESET} Fichiers déjà à jour (ignorés): {tot_skip}")
    print(f"  {C_BLUE}•{C_RESET} Erreurs                       : {C_RED if tot_err else C_GREEN}{tot_err}{C_RESET}")
    print(f"  {C_BLUE}•{C_RESET} Dossier                       : {C_ORANGE}{out_root}{C_RESET}")
    print(sep)
    if tot_err:
        print(f"\n{C_RED}Détail des erreurs :{C_RESET}")
        for s in all_stats:
            for e in s["errors"]:
                print(f"  - {e}")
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
