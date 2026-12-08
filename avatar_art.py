"""
Assets visuels embarqués pour unchk-offline (avatar Bitox HD TrueColor).

100 % bibliothèque standard Python au runtime :
- AVATAR_DATA_URI : portrait détouré PNG-8 (192x192, ~12 Ko) pour la vue principale Web UI.
- AVATAR_TERM_PALETTE / AVATAR_TERM_GRID : portrait HD 34x34 pixels en demi-blocs TrueColor
  (17 lignes de terminal, visage/dreads/visière/veste parfaitement reconnaissables).
- AVATAR_WEB_PALETTE / AVATAR_WEB_GRID : grille typographique TrueColor 46x24 pour le
  Data-Portrait animé dans le tiroir "Voir les détails" de l'interface web.
- render_cli_avatar_block : moteur d'affichage terminal sans retour à la ligne parasite.
"""

from __future__ import annotations

import re
import textwrap
from typing import Dict, List, Tuple

SPEECH_BUBBLE_TEXT = (
    "Hey toi silonek ? Hésite pas à me faire tes retours sur bitoxou@gmail.com"
)

AVATAR_DATA_URI = (
    "data:image/png;base64,"
    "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"
    "AAAAAElFTkSuQmCC"
)

# Portrait HD 34x34 pixels (17 lignes terminal en demi-blocs Unicode TrueColor)
AVATAR_TERM_PALETTE: Dict[str, Tuple[int, int, int]] = {
    "0": (87, 84, 77),
    "1": (68, 66, 61),
    "2": (59, 58, 55),
    "3": (104, 98, 98),
    "4": (75, 52, 37),
    "5": (52, 50, 45),
    "6": (91, 89, 85),
    "7": (40, 38, 36),
    "8": (22, 23, 28),
    "9": (34, 27, 28),
    "A": (75, 72, 67),
    "B": (37, 33, 29),
    "C": (53, 45, 38),
    "D": (145, 112, 96),
    "E": (118, 73, 41),
    "F": (167, 100, 53),
    "G": (188, 113, 59),
    "H": (56, 36, 28),
    "I": (202, 124, 67),
    "J": (87, 57, 36),
    "K": (198, 116, 55),
    "L": (219, 130, 60),
    "M": (101, 69, 46),
    "N": (43, 58, 80),
    "O": (26, 32, 44),
    "P": (48, 72, 110),
    "Q": (40, 72, 117),
    "R": (46, 88, 153),
    "S": (92, 153, 224),
    "T": (141, 184, 228),
    "U": (81, 111, 155),
    "V": (70, 124, 203),
    "W": (149, 200, 250),
    "X": (167, 204, 241),
    "Y": (46, 104, 199),
    "Z": (59, 130, 233),
    "a": (101, 172, 247),
    "b": (107, 183, 253),
    "c": (148, 88, 45),
    "d": (104, 134, 175),
    "e": (162, 137, 121),
    "f": (89, 52, 28),
    "g": (117, 194, 254),
    "h": (214, 218, 219),
    "i": (181, 109, 59),
    "j": (212, 134, 75),
    "k": (185, 182, 172),
    "l": (197, 111, 49),
    "m": (163, 162, 159),
    "n": (254, 254, 244),
    "o": (200, 196, 187),
    "p": (192, 187, 180),
    "q": (249, 247, 235),
    "r": (214, 211, 203),
    "s": (236, 235, 227),
    "t": (201, 199, 193),
    "u": (241, 238, 227),
    "v": (230, 227, 219),
    "w": (218, 216, 215),
}

AVATAR_TERM_GRID: List[str] = [
    "..................................",
    "............0123421530............",
    "..........364577888912............",
    "..........A7889B98BCB8500.........",
    "........A58888B8888888B3..........",
    "........D18C8988888898B92.........",
    "........18BB8B8EFGE9989B7A3.......",
    ".......1888884HGIIIJ488BB.........",
    "......6AB888844KKKLM498B9A........",
    "........88889HJDDDDMM48886........",
    ".......3788NOPQRSSRRTUP884........",
    ".......1288QRRRRRSRPSVR896UWX.....",
    "........578NYRVZ33ZSaSP92UabW.....",
    "........288C3UUUcK3deDJHNdaW......",
    "........6OHfccKcfEcLLcE9RgTh......",
    ".........A7JciGFEciIKDMNUgT.......",
    "..........48fKicEccijcOUSW........",
    "..........XP8FGcEEFKj4QbT.........",
    ".........WbUR4ciGKjiF3Sg..........",
    "........XgbSN4H4ccEJG3S...........",
    ".......SbbSTkDf988HFlHm...........",
    "......hWSbSmnno3J4Fjepn...........",
    "......XXaSdhqqnnr3osqnnm..........",
    "......XTTtpmtquqv3vqqnumk.........",
    "......Xvvwwmohqqv3vuqqrqnvk.......",
    "....mvqnhqqsvuvsq3quqvvqnnnv......",
    "...knnnqqnnnwwvww3hvqvwqqqnnno....",
    "...tnnqvqnnnqwqnqmqnqsquqqnqns....",
    "....onnwqnnnnqqnnmsnnqwsnnqnn.....",
    ".....rqqnnqqqqqqnmrqqwhnnnnn.m....",
    "......tvnnnnnnnqnmrnwhnnnnn.m.....",
    "..........qnnnnnnmqnqnnn..........",
    ".............nnnntvqn.............",
    "..................................",
]

# Grille typographique TrueColor 46x24 pour le Data-Portrait Web UI
AVATAR_WEB_PALETTE: Dict[str, str] = {
    "0": "#646065",
    "1": "#74706a",
    "2": "#44484e",
    "3": "#57484e",
    "4": "#595855",
    "5": "#67635b",
    "6": "#784a4e",
    "7": "#8a554e",
    "8": "#995b4e",
    "9": "#a9674e",
    "A": "#da834e",
    "B": "#d37c4e",
    "C": "#c8774e",
    "D": "#a47357",
    "E": "#906859",
    "F": "#64484e",
    "G": "#95938c",
    "H": "#444956",
    "I": "#445381",
    "J": "#444a78",
    "K": "#445ca8",
    "L": "#5995de",
    "M": "#446bc6",
    "N": "#444983",
    "O": "#7089ad",
    "P": "#a3a2a0",
    "Q": "#444967",
    "R": "#556ca2",
    "S": "#4472d2",
    "T": "#6aa3e3",
    "U": "#555a6b",
    "V": "#68abf3",
    "W": "#84c3fc",
    "X": "#a4cbf5",
    "Y": "#b3d5f5",
    "Z": "#697aa4",
    "a": "#b76b4e",
    "b": "#476a97",
    "c": "#79c6ff",
    "d": "#95c8fa",
    "e": "#78befe",
    "f": "#99b3cc",
    "g": "#6cb7fe",
    "h": "#5d8dc4",
    "i": "#5aa8fa",
    "j": "#d3c9b6",
    "k": "#c5c2bb",
    "l": "#d9dee0",
    "m": "#fefef5",
    "n": "#f8f7ea",
    "o": "#d4af92",
    "p": "#d2cdc6",
    "q": "#bbb9b5",
    "r": "#f0eee7",
    "s": "#ebe9e2",
    "t": "#dadad5",
    "u": "#e5e3dc",
    "v": "#c9c7c2",
    "w": "#d4d1cb",
}

AVATAR_WEB_GRID: List[str] = [
    "..............................................",
    "..............0122222222222223................",
    ".............22222222222222222245.............",
    "...........0222222222222222222222.............",
    "...........2222222222678722222222224..........",
    ".........222222222329ABBAC232222222...........",
    "..........52222222229DDEDE2FF222222G..........",
    "..........22222H2HIJJKLLMNNOPNJ2220...........",
    "..........22222QRKRRLMIRMSKTLSJ222UOVWXY......",
    "...........22222U0RZZ07aEROPE0232bRVcdX.......",
    "...........12223E9aCa6F68CABC9E22LceY.........",
    ".............22229aa96677ECCA32QLTWX..........",
    ".............fWQ229aa8779CCC92bged............",
    "...........degghb233689998699bLd..............",
    ".........dWeggifjGEF22222F8C62k...............",
    "........lYegiLhPmmmnjPEFEoojpnmq..............",
    "........YdLfffPqklnnnmrHqmnmmmsqqq............",
    "........turuustvvwtrnnn4vnunnuwsmmntv.........",
    "....Ptummmmnmmnmstuulus4kuunstunmmmmmnsw......",
    ".....ummmntnmnmmmstnmnn0vmnnnnssnmmmmmmmP.....",
    "......pumnrmmmnmnmmnmnmGPmnmnutrmmmmmmrp......",
    "........wwnmmnmmmmmmmnmPPmnrsmmmmmmmn.Gv......",
    "...............mmmmmmnmPkmssnmm...............",
    "..............................................",
]

# Alias de compatibilité
AVATAR_MASK_WEB = AVATAR_WEB_GRID
AVATAR_MASK_CLI = AVATAR_TERM_GRID

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_RESET = "\033[0m"
_DIM = "\033[90m"
_BOLD = "\033[1m"
_CYAN = "\033[96m"
_GREEN = "\033[32;1m"


def visible_len(text: str) -> int:
    """Longueur visible d'une chaîne sans les séquences ANSI."""
    return len(_ANSI_RE.sub("", text))


def clamp_ansi(text: str, max_cols: int) -> str:
    """Tronque proprement une chaîne pouvant contenir des codes ANSI à max_cols colonnes visibles."""
    if max_cols <= 0:
        return ""
    if visible_len(text) <= max_cols:
        return text
    out: List[str] = []
    vis = 0
    i = 0
    n = len(text)
    has_ansi = False
    while i < n and vis < max_cols:
        if text[i] == "\x1b":
            m = _ANSI_RE.match(text, i)
            if m:
                out.append(m.group(0))
                has_ansi = True
                i = m.end()
                continue
        out.append(text[i])
        vis += 1
        i += 1
    if has_ansi:
        out.append(_RESET)
    return "".join(out)


def _dim_rgb(rgb: Tuple[int, int, int]) -> Tuple[int, int, int]:
    """Convertit un pixel en gris-bleu sombre lisible (zone pas encore remplie)."""
    r, g, b = rgb
    lum = int((0.299 * r + 0.587 * g + 0.114 * b) * 0.38)
    lum = max(34, min(115, lum))
    return (lum, lum, min(135, int(lum * 1.18)))


def _pixel_rgb(ch: str, py: int, fill_y: int, is_running: bool) -> Tuple[int, int, int] | None:
    if ch == ".":
        return None
    base = AVATAR_TERM_PALETTE.get(ch)
    if base is None:
        return None
    if is_running and py == fill_y:
        return (56, 189, 248)  # Ligne lumineuse bleu électrique au niveau de remplissage
    if py >= fill_y:
        return base
    return _dim_rgb(base)


def _render_hd_portrait_lines(percent: float, use_color: bool, is_running: bool) -> List[str]:
    """Rend le portrait 34x34 en 17 lignes de demi-blocs Unicode TrueColor (▀ / ▄)."""
    grid = AVATAR_TERM_GRID
    h = len(grid)
    w = len(grid[0])
    # fill_y : 0 = 100 % rempli, h = 0 % rempli
    if percent >= 99.9:
        fill_y = -1
    elif percent <= 0.1:
        fill_y = h + 1
    else:
        fill_y = int(round(h * (1.0 - percent / 100.0)))

    out_lines: List[str] = []
    for y in range(0, h, 2):
        top_row = grid[y]
        bot_row = grid[y + 1] if (y + 1) < h else ("." * w)
        if not use_color:
            # Fallback ASCII sobre si couleur désactivée
            chars = []
            for x in range(w):
                has_t = top_row[x] != "."
                has_b = bot_row[x] != "."
                if has_t and has_b:
                    chars.append("#" if y >= fill_y else ":")
                elif has_t:
                    chars.append("^" if y >= fill_y else ".")
                elif has_b:
                    chars.append("_" if (y + 1) >= fill_y else ".")
                else:
                    chars.append(" ")
            out_lines.append("".join(chars))
            continue

        parts: List[str] = []
        active_seq = ""
        for x in range(w):
            ct = _pixel_rgb(top_row[x], y, fill_y, is_running)
            cb = _pixel_rgb(bot_row[x], y + 1, fill_y, is_running)
            if ct is None and cb is None:
                if active_seq:
                    parts.append(_RESET)
                    active_seq = ""
                parts.append(" ")
            elif ct is not None and cb is None:
                seq = f"\033[38;2;{ct[0]};{ct[1]};{ct[2]}m\033[49m"
                if seq != active_seq:
                    parts.append(seq)
                    active_seq = seq
                parts.append("▀")
            elif ct is None and cb is not None:
                seq = f"\033[38;2;{cb[0]};{cb[1]};{cb[2]}m\033[49m"
                if seq != active_seq:
                    parts.append(seq)
                    active_seq = seq
                parts.append("▄")
            else:
                seq = f"\033[38;2;{ct[0]};{ct[1]};{ct[2]}m\033[48;2;{cb[0]};{cb[1]};{cb[2]}m"
                if seq != active_seq:
                    parts.append(seq)
                    active_seq = seq
                parts.append("▀")
        if active_seq:
            parts.append(_RESET)
        out_lines.append("".join(parts))
    return out_lines


def _build_speech_bubble(max_inner: int, tick: int, done: bool, paused: bool, failed: bool = False) -> List[str]:
    """Construit la bulle animée avec effet machine à écrire."""
    if paused:
        full_text = "Pause propre ! Tu peux reprendre exactement ici avec le choix 1."
    elif failed:
        full_text = "Oups, coupure réseau ! Tes fichiers partiels sont gardés pour reprendre."
    else:
        full_text = SPEECH_BUBBLE_TEXT

    if done or paused or failed:
        shown = full_text
    else:
        cycle = len(full_text) + 38
        pos = min(len(full_text), (tick * 2) % cycle + 6)
        cursor = "_" if (tick % 2 == 0 and pos < len(full_text)) else ""
        shown = full_text[:pos] + cursor

    wrap_w = max(20, max_inner)
    full_wrapped = textwrap.wrap(full_text, width=wrap_w) or [""]
    inner_w = max(20, min(wrap_w, max(len(x) for x in full_wrapped)))
    wrapped = (textwrap.wrap(shown, width=inner_w) or [""])[:3]

    top = "  +" + "-" * (inner_w + 2) + "+"
    bot = "  +" + "-" * (inner_w + 2) + "+"
    rows = [top]
    for idx, line in enumerate(wrapped):
        prefix = "< |" if idx == 1 else "  |"
        rows.append(f"{prefix} {line.ljust(inner_w)} |")
    while len(rows) < 4:
        prefix = "< |" if len(rows) == 2 else "  |"
        rows.append(f"{prefix} {' ' * inner_w} |")
    rows.append(bot)
    return rows


def render_cli_avatar_block(
    percent: float,
    metrics_text: str,
    summary_line: str,
    detail_line: str = "",
    term_width: int = 100,
    tick: int = 0,
    use_color: bool = True,
    done: bool = False,
    paused: bool = False,
    failed: bool = False,
) -> List[str]:
    """
    Génère un bloc fixe multi-lignes pour le terminal :
    - Portrait HD TrueColor de Bitox (34x34 en 17 lignes) qui se remplit de bas en haut.
    - Bulle animée + barre de progression + métriques live à droite (si largeur >= 76).
    Chaque ligne est strictement bornée à (term_width - 2) colonnes visibles (zéro wrap).
    """
    max_cols = max(32, int(term_width) - 2)
    pct = max(0.0, min(100.0, float(percent)))
    is_running = (not done) and (not paused) and (not failed)

    # Mode ultra-compact si fenêtre très étroite (< 52 cols)
    if max_cols < 52:
        bar_w = max(10, min(20, max_cols - 16))
        filled = int(round((pct / 100.0) * bar_w))
        bar = "#" * filled + "-" * (bar_w - filled)
        l1 = clamp_ansi(f"  [{bar}] {pct:5.1f} %", max_cols)
        l2 = clamp_ansi(f"  {summary_line}", max_cols)
        return [l1, l2]

    portrait_lines = _render_hd_portrait_lines(pct, use_color=use_color, is_running=is_running)
    rows_n = len(portrait_lines)
    portrait_w = len(AVATAR_TERM_GRID[0])
    show_side = max_cols >= (portrait_w + 38)
    lines: List[str] = []

    if show_side:
        right_w = max_cols - portrait_w - 4
        bubble = _build_speech_bubble(min(46, right_w - 6), tick, done, paused, failed=failed)
        bar_w = max(16, min(30, right_w - 10))
        filled_b = int(round((pct / 100.0) * bar_w))
        if use_color:
            bar_str = f"{_GREEN}{'#' * filled_b}{_DIM}{'-' * (bar_w - filled_b)}{_RESET}"
            pct_str = f"{_BOLD}{pct:5.1f} %{_RESET}"
        else:
            bar_str = "#" * filled_b + "-" * (bar_w - filled_b)
            pct_str = f"{pct:5.1f} %"

        if paused:
            state_label = "Téléchargement en pause"
        elif failed:
            state_label = "Téléchargement interrompu"
        elif done:
            state_label = "Téléchargement terminé"
        else:
            state_label = "Téléchargement en cours"

        # Bandeau de flux de données défilant sous la barre
        clean_stream = re.sub(r"\s+", " · ", (metrics_text or "").strip()) + " · "
        ticker_w = max(16, min(42, right_w - 4))
        if len(clean_stream) < ticker_w:
            clean_stream = clean_stream * 3
        off = (tick * 2) % len(clean_stream)
        ticker = (clean_stream + clean_stream)[off : off + ticker_w]

        right_panel: List[str] = [
            "",
            "",
            bubble[0],
            bubble[1],
            bubble[2],
            bubble[3],
            bubble[4],
            "",
            f"  {state_label} : {pct_str}",
            f"  [{bar_str}]",
            f"  {summary_line}",
            f"  {detail_line}" if detail_line else "",
            "",
            f"  {_DIM if use_color else ''}{ticker}{_RESET if use_color else ''}",
            f"  {_DIM if use_color else ''}Ctrl+C : mettre en pause / retour menu{_RESET if use_color else ''}",
        ]
        for y in range(rows_n):
            rp = right_panel[y] if y < len(right_panel) else ""
            if use_color and y in (2, 3, 4, 5, 6):
                rp = f"{_CYAN}{rp}{_RESET}"
            combined = f"  {portrait_lines[y]}  {rp}"
            lines.append(clamp_ansi(combined, max_cols))
    else:
        for pl in portrait_lines:
            lines.append(clamp_ansi(f"  {pl}", max_cols))
        bar_w = max(14, min(28, max_cols - 16))
        filled_b = int(round((pct / 100.0) * bar_w))
        bar_str = "#" * filled_b + "-" * (bar_w - filled_b)
        lines.append(clamp_ansi(f"  [{bar_str}] {pct:5.1f} %", max_cols))
        lines.append(clamp_ansi(f"  {summary_line}", max_cols))

    return lines
