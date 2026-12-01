#!/usr/bin/env python3
"""
SoloTone — Guitar Amp Processor · Looper · Tuner · Metronome
Run:
    pip install -r requirements.txt
    python solotone.py

nam_engine.py (same folder) holds the NAM/WaveNet inference engine and
is a required sibling module, not an optional extra — it has no UI
dependency of its own, which is what let it split out cleanly.
"""

import copy
import json
import math
import os
import re
import sys

try:
    from version import VERSION_FULL, CHANGELOG
except ImportError:
    VERSION_FULL = 'unknown'
    CHANGELOG = []
from nam_engine import NamLoadError, load_nam
from pedals import PedalChain, DEFAULT_PEDAL_ORDER, AMP_MARKER, normalize_order
import queue
import threading
import time
import traceback
import faulthandler
import collections
import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk, messagebox, filedialog, colorchooser, simpledialog

import numpy as np

import ai_tone

try:
    import sounddevice as sd
except Exception as e:      # OSError: no PortAudio library. PortAudioError: no audio server to talk to (Linux).
    sd = None
    _SD_IMPORT_ERROR = e
else:
    _SD_IMPORT_ERROR = None

try:
    import scipy.signal as spsig
    HAS_SCIPY = True
except ImportError:
    HAS_SCIPY = False

try:
    import rtmidi
    HAS_MIDI = True
except ImportError:
    HAS_MIDI = False

try:
    from PIL import Image, ImageDraw, ImageFont, ImageTk
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

SAMPLE_RATE = 44100
NOTE_NAMES = ['C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B']
TRANSPOSITIONS = {
    'C  (Concert)': 0,
    'Bb (Trumpet/Clarinet/Tenor Sax)': 2,
    'Eb (Alto Sax/Baritone)': 9,
    'F  (French Horn)': 7,
}

# Keysyms that are pure modifiers — never accepted as a keybind on their
# own (Learn mode ignores a bare tap of these) since they carry no signal
# by themselves and are usually held alongside another key anyway.
KEY_MODIFIER_KEYSYMS = {
    'Shift_L', 'Shift_R', 'Control_L', 'Control_R', 'Alt_L', 'Alt_R',
    'Caps_Lock', 'Num_Lock', 'Scroll_Lock', 'Super_L', 'Super_R', 'Menu',
}

# Guitar tuning presets — each entry is a list of 6 (note_name, octave) targets,
# ordered low-to-high (string 6 to string 1).
# Midi note = (octave+1)*12 + note_index
def _midi(note, octave):
    return (octave + 1) * 12 + NOTE_NAMES.index(note)

NOTE_NAMES_FLAT = ['C','Db','D','Eb','E','F','Gb','G','Ab','A','Bb','B']

# Tunings whose own name uses flat nomenclature ("Eb standard") should
# display every string's note as a flat, not the internally-stored sharp
# spelling (D#) — matching how a real hardware tuner would label it.
GUITAR_TUNING_USE_FLATS = {'Eb standard'}

GUITAR_TUNINGS = {
    'Standard (EADGBe)':      [('E',2),('A',2),('D',3),('G',3),('B',3),('E',4)],
    'Eb standard':            [('D#',2),('G#',2),('C#',3),('F#',3),('A#',3),('D#',4)],
    'D standard':             [('D',2),('G',2),('C',3),('F',3),('A',3),('D',4)],
    'Drop D':                 [('D',2),('A',2),('D',3),('G',3),('B',3),('E',4)],
    'Drop C':                 [('C',2),('G',2),('C',3),('F',3),('A',3),('D',4)],
    'Drop B':                 [('B',1),('F#',2),('B',2),('E',3),('G#',3),('C#',4)],
    'Drop A':                 [('A',1),('E',2),('A',2),('D',3),('F#',3),('B',3)],
    'Open G (DGDGBd)':        [('D',2),('G',2),('D',3),('G',3),('B',3),('D',4)],
    'Open D (DADf#Ad)':       [('D',2),('A',2),('D',3),('F#',3),('A',3),('D',4)],
    'Open E (EBEg#Be)':       [('E',2),('B',2),('E',3),('G#',3),('B',3),('E',4)],
    'Open A (EAEAc#e)':       [('E',2),('A',2),('E',3),('A',3),('C#',4),('E',4)],
    'Open C (CGCGCe)':        [('C',2),('G',2),('C',3),('G',3),('C',4),('E',4)],
    'DADGAD':                 [('D',2),('A',2),('D',3),('G',3),('A',3),('D',4)],
    'Double Drop D':          [('D',2),('A',2),('D',3),('G',3),('B',3),('D',4)],
    'None (chromatic)':       None,   # disables string readout, shows raw note
}

# Bass tuning presets — same (note, octave) format, low-to-high. Bass
# fundamentals run roughly an octave below the guitar strings they share a
# name with (e.g. bass E1 vs guitar E2), so these are a separate list
# rather than an extension of GUITAR_TUNINGS, selected via the tuner's
# Guitar/Bass instrument toggle rather than mixed into one dropdown.
BASS_TUNINGS = {
    'Bass Standard (EADG)':   [('E',1),('A',1),('D',2),('G',2)],
    'Bass 5-String (BEADG)':  [('B',0),('E',1),('A',1),('D',2),('G',2)],
    'Bass Drop D (DADG)':     [('D',1),('A',1),('D',2),('G',2)],
    'None (chromatic)':       None,
}

# Pre-compute midi numbers for every tuning, guitar and bass alike, keyed
# by name — the tuner looks numbers up here regardless of which instrument
# mode is currently selected.
ALL_TUNINGS = {**GUITAR_TUNINGS, **BASS_TUNINGS}
GUITAR_TUNING_MIDI = {
    name: [_midi(n, o) for n, o in strings] if strings else None
    for name, strings in ALL_TUNINGS.items()
}

def closest_string(freq_hz, tuning_midi, a4=440.0):
    """Return (string_index 0-5, cents_off) for the closest string target.
    Returns (None, 0) if freq is None or tuning is None."""
    if freq_hz is None or tuning_midi is None:
        return None, 0.0
    midi_detected = 69 + 12 * math.log2(freq_hz / a4)
    best_idx, best_dist = 0, float('inf')
    for i, target in enumerate(tuning_midi):
        dist = abs(midi_detected - target)
        if dist < best_dist:
            best_dist = dist; best_idx = i
    cents = (midi_detected - tuning_midi[best_idx]) * 100.0
    return best_idx, cents
def closest_string_folded(freq_hz, tuning_midi, a4=440.0):
    """Return (string_index, cents_off) for the string whose NOTE is closest
    to freq_hz, ignoring octave. Octave errors are the commonest pitch-
    detection mistake on a low string, and for tuning they don't matter —
    a flat A is a flat A in any octave — so the match is made on the note
    alone (cents_off is then within +-600) and the string's actual octave
    only breaks ties between strings sharing a note, preferring the lower
    string. Returns (None, 0.0) when there is no pitch or no tuning."""
    if freq_hz is None or not tuning_midi:
        return None, 0.0
    m = 69 + 12 * math.log2(freq_hz / a4)
    best = None
    for i, target in enumerate(tuning_midi):
        d = (m - target + 6.0) % 12.0 - 6.0            # semitones off, -6..+6
        key = (round(abs(d), 2), abs(m - target), i)
        if best is None or key < best[0]:
            best = (key, i, d)
    return best[1], best[2] * 100.0

def tuning_search_range(tuning_midi, a4=440.0):
    """(fmin, fmax) worth searching for a tuning: a little below its lowest
    string (a whole step flat) to well above its highest. Anything outside
    is a harmonic or noise, never a string being tuned."""
    f = lambda m: a4 * 2 ** ((m - 69) / 12.0)
    return max(20.0, 0.8 * f(min(tuning_midi))), 1.45 * f(max(tuning_midi))

# DEFAULT_ACCENT/DEFAULT_BG are the factory theme, used by the Settings
# tab's Appearance section "Reset to defaults" button. ACCENT/BG (and
# PANEL/ACCENT_DARK/ACCENT_DIM, derived from them — see
# _recompute_derived_theme()) are plain module-level names rather than
# class constants because they're read by dozens of widget-construction
# call sites across every tab; App._apply_theme() mutates them via
# `global` and rebuilds the UI so every widget picks up the new values,
# the same way changing any other Python module global would only take
# effect on the next code that reads it.
DEFAULT_ACCENT = '#1F7E89'   # teal — the app's one highlight color
DEFAULT_BG     = '#121212'   # neutral dark grey

BG          = DEFAULT_BG
PANEL       = '#1c1c1c'      # derived from BG — see _recompute_derived_theme()
BG_WELL     = '#0e0e0e'      # derived from BG — a recessed shade for gauge/progress wells
ACCENT      = DEFAULT_ACCENT
ACCENT_DARK = '#0a2427'      # derived from ACCENT — near-black tint, text/labels drawn ON an ACCENT background
ACCENT_DIM  = '#123a3f'      # derived from ACCENT — a background wash behind ACCENT-colored text/highlights
RED         = '#ff6b6b'
FG          = '#e8eef2'
DIM         = '#7d8891'
FF          = 'DejaVu Sans Mono'

def _hex_to_rgb(h):
    h = h.lstrip('#')
    return tuple(int(h[i:i+2], 16) for i in (0, 2, 4))

def _rgb_to_hex(rgb):
    return '#%02x%02x%02x' % tuple(max(0, min(255, int(round(c)))) for c in rgb)

def _scale_color(hex_color, factor):
    """Multiply each RGB channel by `factor` (0=black, 1=unchanged),
    clamped to a valid byte — used to derive a darker tint of a color
    (e.g. ACCENT_DARK/ACCENT_DIM from ACCENT) without a separate
    hand-picked literal that could go stale if the base color changes."""
    r, g, b = _hex_to_rgb(hex_color)
    return _rgb_to_hex((r * factor, g * factor, b * factor))

def _lighten_color(hex_color, amount):
    """Add a flat amount (-255..255) to each RGB channel, clamped —
    used to derive PANEL as a step lighter than BG."""
    r, g, b = _hex_to_rgb(hex_color)
    return _rgb_to_hex((r + amount, g + amount, b + amount))

def _valid_hex_color(s):
    """True if `s` is a plain '#rrggbb' string — the only shape ever
    written to theme_accent/theme_bg, but session/settings files are
    user-editable text, so anything read back from one is untrusted
    until checked."""
    if not isinstance(s, str) or len(s) != 7 or s[0] != '#':
        return False
    try:
        int(s[1:], 16)
        return True
    except ValueError:
        return False

def _pick_ui_font():
    """FF names a font that isn't installed on most machines (DejaVu Sans
    Mono ships with many Linux distros, not Windows or macOS). Tk silently
    substitutes something when a family is missing, and which something
    varies by machine, which shifts every character-width-based layout.
    Resolve it once at startup to the first family that actually exists, so
    the substitution is explicit and consistent."""
    global FF
    try:
        import tkinter.font as tkfont
        fams = set(tkfont.families())
    except Exception:
        return
    for cand in ('DejaVu Sans Mono', 'Arial', 'Helvetica', 'DejaVu Sans'):
        if cand in fams:
            FF = cand
            return

def _recompute_derived_theme():
    """(Re)derive PANEL/ACCENT_DARK/ACCENT_DIM from the current BG/ACCENT.
    Called once at import with the factory defaults, and again by
    App._apply_theme() whenever the user changes either color from the
    Settings tab's Appearance section."""
    global PANEL, BG_WELL, ACCENT_DARK, ACCENT_DIM
    PANEL       = _lighten_color(BG, 10)
    BG_WELL     = _scale_color(BG, 0.78)
    ACCENT_DARK = _scale_color(ACCENT, 0.18)
    ACCENT_DIM  = _scale_color(ACCENT, 0.35)

_recompute_derived_theme()

# Tk photo images referenced only by ttk styles (never by a widget
# attribute) have nothing else keeping Python from garbage-collecting
# them, which silently blanks the widget — this module-level list is
# that reference, for the app's lifetime. See _rounded_rect_image() /
# App._setup_rounded_buttons().
_UI_IMAGE_REFS = []

def _rounded_rect_image(size, radius, fill, outline=None, outline_width=1, scale=4):
    """A small anti-aliased rounded-rectangle PIL Image, drawn at `scale`x
    and downsampled — Tk/ttk has no native border-radius, so a rounded
    button is one of these handed to ttk as a 9-slice image element
    (see _setup_rounded_buttons) instead of a real vector shape. Used
    directly (transparent background) for the Pedals tab's icons, which
    are drawn onto a Canvas — Tk's Canvas alpha-composites correctly.
    ttk's own image *style element* does not composite this cleanly
    (it showed a stray opaque fringe in testing, likely resize/ringing
    artifacts at the fully-transparent edge), so button assets go through
    _button_asset_image() below instead, which never has a transparent
    pixel to begin with."""
    w, h = size
    pad = outline_width if outline else 0
    big = Image.new('RGBA', (w * scale, h * scale), (0, 0, 0, 0))
    d = ImageDraw.Draw(big)
    d.rounded_rectangle(
        [pad * scale // 2, pad * scale // 2,
         w * scale - 1 - pad * scale // 2, h * scale - 1 - pad * scale // 2],
        radius=radius * scale, fill=fill, outline=outline,
        width=(outline_width * scale) if outline else 0)
    return big.resize((w, h), Image.LANCZOS)

def _button_asset_image(size, radius, fill, outline, backdrop, outline_width=1):
    """Like _rounded_rect_image, but composited onto an OPAQUE `backdrop`
    fill rather than a transparent one, so there is no alpha edge for
    ttk's image element to render incorrectly — the corners are simply
    solid backdrop-colored pixels, matching the PANEL-colored frame every
    button in this app is placed on."""
    shape = _rounded_rect_image(size, radius, fill, outline, outline_width)
    base = Image.new('RGBA', size, _hex_to_rgb(backdrop) + (255,))
    base.paste(shape, (0, 0), shape)
    return base

def _gradient_button_image(size, radius, top, bottom, outline, backdrop, scale=4):
    """A rounded button with a soft vertical gradient (top -> bottom), a 1 px outline and a faint highlight along the top
    edge, composited onto an opaque `backdrop` (same reason as _button_asset_image)."""
    w, h = size
    S = scale
    big = (w * S, h * S)
    base = Image.new('RGBA', big, _hex_to_rgb(backdrop) + (255,))

    def mask(inset):
        m = Image.new('L', big, 0)
        ImageDraw.Draw(m).rounded_rectangle((inset * S, inset * S, big[0] - 1 - inset * S, big[1] - 1 - inset * S),
                                            radius=max(1, (radius - inset) * S), fill=255)
        return m
    base.paste(Image.new('RGBA', big, _hex_to_rgb(outline) + (255,)), (0, 0), mask(0))
    grad = Image.new('RGBA', big, (0, 0, 0, 255))
    d = ImageDraw.Draw(grad)
    t, b = _hex_to_rgb(top), _hex_to_rgb(bottom)
    for y in range(big[1]):
        k = y / max(1, big[1] - 1)
        d.line([(0, y), (big[0], y)], fill=tuple(int(t[i] + (b[i] - t[i]) * k) for i in range(3)) + (255,))
    hi = _lighten_color(top, 14)
    d.line([(radius * S, S + 1), (big[0] - radius * S, S + 1)], fill=_hex_to_rgb(hi) + (255,), width=max(1, S // 2))
    base.paste(grad, (0, 0), mask(1))
    return base.resize(size, Image.LANCZOS)


def _folder_tab_image(size, fill, outline, backdrop, slope=7, radius=4, gap=1, scale=4):
    """A file-folder tab: flat top with rounded shoulders, sides that slope
    outward towards the bottom (like the tab on a manila folder), outlined
    on the top and sides but NOT along the bottom, so a selected tab runs
    straight into the panel below it. `gap` transparent-looking columns
    are left on each side, which is what puts a small gap between
    neighbouring tabs; the shape is composited onto an opaque `backdrop`
    (the notebook's own background) for the same reason _button_asset_image
    does it — ttk's image elements render a see-through edge badly."""
    w, h = size
    S = scale
    left, right = gap, w - gap
    pts = [(left, h + 2), (left + slope, radius)]
    cx = left + slope + radius                       # left shoulder: quarter circle, 180 deg -> 270 deg
    pts += [(cx + radius * math.cos(math.radians(a)), radius + radius * math.sin(math.radians(a)))
            for a in range(180, 271, 15)]
    cx = right - slope - radius                      # right shoulder: 270 deg -> 360 deg
    pts += [(cx + radius * math.cos(math.radians(a)), radius + radius * math.sin(math.radians(a)))
            for a in range(270, 361, 15)]
    pts += [(right, h + 2)]
    big = Image.new('RGB', (w * S, h * S), _hex_to_rgb(backdrop))
    d = ImageDraw.Draw(big)
    scaled = [(x * S, y * S) for x, y in pts]
    d.polygon(scaled, fill=fill)
    d.line(scaled, fill=outline, width=S, joint='curve')
    return big.resize((w, h), Image.LANCZOS)

MAX_IR_SLOTS = 5

# The third-party firmware the optional Tank-G tab needs on the pedal (shown, with a link, at the top of that tab).
ULTRARIG_URL = 'https://github.com/manuaguirre9/ultrarig'

# ─────────────────────────────────────────────────────────────
# Sound synthesis helpers
# ─────────────────────────────────────────────────────────────

def _hp(x, fc, sr=SAMPLE_RATE):
    dt = 1.0 / sr
    rc = 1.0 / (2 * np.pi * max(1.0, fc))
    a  = rc / (rc + dt)
    y  = np.zeros_like(x)
    py, px = x[0], x[0]
    y[0] = x[0]
    for i in range(1, len(x)):
        y[i] = a * (py + x[i] - px)
        py, px = y[i], x[i]
    return y

def _norm(w, g=1.0):
    m = np.max(np.abs(w))
    return (w / m * g).astype(np.float32) if m > 1e-9 else w.astype(np.float32)

def _make_click(f, dur, decay=40.0):
    t = np.linspace(0, dur, int(SAMPLE_RATE * dur), endpoint=False)
    return _norm(np.sin(2*np.pi*f*t) * np.exp(-t*decay))

def _make_mech(dur, decay, fc, g=1.0):
    n = int(SAMPLE_RATE * dur); t = np.linspace(0, dur, n, endpoint=False)
    return _norm(_hp(np.random.uniform(-1,1,n), fc) * np.exp(-t*decay), g)

def _make_wood(f, dur, decay, g=1.0):
    n = int(SAMPLE_RATE * dur); t = np.linspace(0, dur, n, endpoint=False)
    env = np.exp(-t*decay)
    return _norm(np.sin(2*np.pi*f*t)*env*0.75 + np.random.uniform(-1,1,n)*np.exp(-t*400)*0.4, g)

def _make_hihat(dur, decay, fc, g=1.0):
    n = int(SAMPLE_RATE * dur); t = np.linspace(0, dur, n, endpoint=False)
    return _norm(_hp(np.random.uniform(-1,1,n), fc) * np.exp(-t*decay), g)

def _make_crash(dur, decay, g=1.0):
    n = int(SAMPLE_RATE * dur); t = np.linspace(0, dur, n, endpoint=False)
    ratios = [1.0, 1.483, 1.932, 2.548, 2.996, 3.386, 4.236, 5.104]
    tone = sum(np.sin(2*np.pi*280*r*t + np.random.uniform(0, 2*np.pi)) for r in ratios) / len(ratios)
    noise = _hp(np.random.uniform(-1,1,n), 3500)
    mix = (tone*0.35 + noise*0.55) * np.exp(-t*decay) * np.minimum(1.0, t/0.004)
    return _norm(mix, g)

def _make_blip(f, dur, decay, g=1.0):
    n = int(SAMPLE_RATE * dur); t = np.linspace(0, dur, n, endpoint=False)
    sq = np.sign(np.sin(2*np.pi*f*t))
    return _norm((0.6*sq + 0.4*np.sin(2*np.pi*f*2*t)) * np.exp(-t*decay), g)

SOUND_KITS = ['Classic Beep', 'Mechanical Click', 'Wood Block', 'Cymbal & Crash', 'Digital Blip']

def build_kit(name):
    if name == 'Classic Beep':
        return dict(accent=_make_click(1750,.05,40), main=_make_click(1100,.045,40), sub=_make_click(750,.03,40))
    if name == 'Mechanical Click':
        return dict(accent=_make_mech(.014,700,3200,1.0), main=_make_mech(.011,900,2500,0.8), sub=_make_mech(.008,1200,2000,0.5))
    if name == 'Wood Block':
        return dict(accent=_make_wood(1500,.06,55,1.0), main=_make_wood(1000,.05,65,0.85), sub=_make_wood(1300,.035,90,0.5))
    if name == 'Cymbal & Crash':
        return dict(accent=_make_crash(1.1,3.2,1.0), main=_make_hihat(.07,170,6500,0.85), sub=_make_hihat(.045,260,7500,0.5))
    if name == 'Digital Blip':
        return dict(accent=_make_blip(1800,.045,55,1.0), main=_make_blip(1200,.04,60,0.8), sub=_make_blip(900,.03,80,0.5))
    raise ValueError(name)

# ─────────────────────────────────────────────────────────────
# Pitch helpers
# ─────────────────────────────────────────────────────────────

# Mains hum (and its harmonics) can look like a perfectly clean, steady note
# at the level of a quiet pickup's signal, so a weak "pitch" sitting on one
# of these frequencies is treated as hum rather than playing.
MAINS_HUM_HZ = [h * k for h in (50.0, 60.0) for k in (1, 2, 3, 4)]
HUM_LEVEL_RMS = 0.004      # above ~ -48 dBFS RMS it's playing, whatever the pitch

_HUM_PROJ_CACHE = {}

def remove_mains_hum(x, base_hz=60.0, sr=SAMPLE_RATE, harmonics=4):
    """Subtract the mains hum (base_hz and its first harmonics) from a
    block by least-squares fitting a sine and cosine at each frequency and
    removing them. Hum is a steady sinusoid, so this takes it out almost
    completely while barely touching a guitar's partials, which are not
    locked to the mains frequency — it is what keeps a quiet single-coil
    pickup's hum from out-shouting the note being tuned."""
    x = np.asarray(x, dtype=np.float64)
    n = len(x)
    key = (n, round(float(base_hz), 3), int(sr), harmonics)
    pinv = _HUM_PROJ_CACHE.get(key)
    if pinv is None:
        t = np.arange(n) / float(sr)
        cols = []
        for k in range(1, harmonics + 1):
            w = 2.0 * np.pi * base_hz * k * t
            cols += [np.sin(w), np.cos(w)]
        basis = np.stack(cols + [np.ones(n)], axis=1)        # plus DC
        pinv = (np.linalg.pinv(basis), basis)
        if len(_HUM_PROJ_CACHE) > 8:
            _HUM_PROJ_CACHE.clear()
        _HUM_PROJ_CACHE[key] = pinv
    pi, basis = pinv
    return (x - basis @ (pi @ x)).astype(np.float32)

def _near_mains_hum(f, tol_hz=1.5):
    return any(abs(f - h) <= tol_hz for h in MAINS_HUM_HZ)

def autocorrelate_pitch(signal, sr, fmin=40.0, fmax=1500.0,
                        min_rms=2e-4, clarity=0.5, first_peak=0.9):
    """Fundamental frequency of a plucked string, or None if there is no
    clear pitch. McLeod's normalized square-difference method: the
    autocorrelation is divided by the signal's own energy at each lag, so
    how LOUD the note is never matters — only how periodic it is. (The
    previous version also gated on an absolute level of -44 dBFS RMS,
    which is above a low-output pickup's signal for most of a note.) The
    first strong peak is taken rather than the tallest, which is what
    stops a weak fundamental from being reported an octave up.
    `min_rms` is only a floor against digital silence."""
    x = np.asarray(signal, dtype=np.float64)
    x = x - x.mean()
    n = len(x)
    rms = float(np.sqrt(np.mean(x * x)))
    if rms < min_rms:
        return None
    lo = max(2, int(sr / fmax))
    hi = min(n // 2, int(math.ceil(sr / fmin)) + 1)
    if hi <= lo + 2:
        return None
    nfft = 1 << (2 * n - 1).bit_length()
    X = np.fft.rfft(x, nfft)
    r = np.fft.irfft(X * np.conj(X), nfft)[:hi + 1]
    cs = np.concatenate(([0.0], np.cumsum(x * x)))
    taus = np.arange(hi + 1)
    m = cs[n - taus] + (cs[n] - cs[taus])
    nsdf = np.where(m > 1e-18, 2.0 * r / np.maximum(m, 1e-18), 0.0)

    # Skip the zero-lag lobe (it is always ~1), then take the highest point
    # of every positive lobe as a candidate period.
    neg = np.nonzero(nsdf[1:] <= 0.0)[0]
    if len(neg) == 0:
        return None
    t = max(int(neg[0]) + 1, lo)
    peaks = []                       # (lag, value)
    while t < hi:
        if nsdf[t] > 0.0:
            best_t, best_v = t, nsdf[t]
            while t < hi and nsdf[t] > 0.0:
                if nsdf[t] > best_v:
                    best_t, best_v = t, nsdf[t]
                t += 1
            if 1 <= best_t < hi:
                peaks.append((best_t, float(best_v)))
        else:
            t += 1
    if not peaks:
        return None
    top = max(v for _, v in peaks)
    lag, val = next((tt, v) for tt, v in peaks if v >= first_peak * top)
    if val < clarity:
        return None
    a_, b_, c_ = nsdf[lag - 1], nsdf[lag], nsdf[lag + 1]
    denom = a_ - 2 * b_ + c_
    lag_f = lag + (0.5 * (a_ - c_) / denom if denom != 0 else 0.0)
    if lag_f <= 0:
        return None
    f = sr / lag_f
    if not (fmin <= f <= fmax):
        return None
    if rms < HUM_LEVEL_RMS and _near_mains_hum(f):
        return None
    return f

def analyze_pitch(freq, a4=440.0, transpose=0):
    if not freq:
        return None
    n = 12 * math.log2(freq / a4)
    midi = 69 + n
    mr   = round(midi)
    cents = (midi - mr) * 100.0
    dm = mr + transpose
    return dict(name=NOTE_NAMES[dm % 12], octave=dm//12-1, cents=cents, freq=freq)

# ─────────────────────────────────────────────────────────────
# Biquad EQ (3-band: low shelf, mid peak, high shelf)
# ─────────────────────────────────────────────────────────────

def _biquad_coefs(ftype, fc, gain_db, Q, sr):
    A  = 10**(gain_db/40.0)
    w0 = 2*np.pi*fc/sr
    cw, sw = np.cos(w0), np.sin(w0)
    al = sw/(2*Q)
    if ftype == 'lowshelf':
        b0 =  A*((A+1)-(A-1)*cw+2*np.sqrt(A)*al)
        b1 = 2*A*((A-1)-(A+1)*cw)
        b2 =  A*((A+1)-(A-1)*cw-2*np.sqrt(A)*al)
        a0 =    (A+1)+(A-1)*cw+2*np.sqrt(A)*al
        a1 = -2*((A-1)+(A+1)*cw)
        a2 =    (A+1)+(A-1)*cw-2*np.sqrt(A)*al
    elif ftype == 'highshelf':
        b0 =  A*((A+1)+(A-1)*cw+2*np.sqrt(A)*al)
        b1 = -2*A*((A-1)+(A+1)*cw)
        b2 =  A*((A+1)+(A-1)*cw-2*np.sqrt(A)*al)
        a0 =    (A+1)-(A-1)*cw+2*np.sqrt(A)*al
        a1 =  2*((A-1)-(A+1)*cw)
        a2 =    (A+1)-(A-1)*cw-2*np.sqrt(A)*al
    else:  # peak
        b0 = 1+al*A; b1 = -2*cw; b2 = 1-al*A
        a0 = 1+al/A; a1 = -2*cw; a2 = 1-al/A
    return np.array([b0,b1,b2])/a0, np.array([a0,a1,a2])/a0

class BiquadState:
    """5-band EQ (2 shelves + 3 peaking bands, graphic-EQ style spacing)
    plus an overall Level trim applied after the bands — a plain gain
    stage, not a filter, for compensating a heavily cut/boosted EQ
    setting back to a usable output level (like a real EQ pedal's own
    Level knob, centered at 0 dB rather than a boost-only control)."""
    def __init__(self, sr=SAMPLE_RATE):
        self.sr = sr
        self.bands = [
            dict(type='lowshelf',  fc=100,  gain=0.0, Q=0.707),
            dict(type='peak',      fc=400,  gain=0.0, Q=1.0),
            dict(type='peak',      fc=1000, gain=0.0, Q=1.0),
            dict(type='peak',      fc=2500, gain=0.0, Q=1.0),
            dict(type='highshelf', fc=6000, gain=0.0, Q=0.707),
        ]
        self.level_db = 0.0
        self._zi = [np.zeros(2) for _ in self.bands]
        self._coefs = [self._calc(i) for i in range(len(self.bands))]

    def _calc(self, i):
        b = self.bands[i]
        b_c, a_c = _biquad_coefs(b['type'], b['fc'], b['gain'], b['Q'], self.sr)
        return b_c, a_c

    def set_gain(self, i, db):
        self.bands[i]['gain'] = db
        self._coefs[i] = self._calc(i)

    def set_level(self, db):
        self.level_db = db

    def process(self, x):
        y = x.astype(np.float64)
        for i, (bc, ac) in enumerate(self._coefs):
            if HAS_SCIPY:
                y, self._zi[i] = spsig.lfilter(bc, ac, y, zi=self._zi[i])
            else:
                # simple direct-form II transposed (good enough for EQ)
                out = np.zeros_like(y)
                z0, z1 = self._zi[i]
                for n in range(len(y)):
                    s = y[n]
                    out[n] = bc[0]*s + z0
                    z0 = bc[1]*s - ac[1]*out[n] + z1
                    z1 = bc[2]*s - ac[2]*out[n]
                self._zi[i] = np.array([z0, z1])
                y = out
        if self.level_db != 0.0:
            y = y * (10.0 ** (self.level_db / 20.0))
        return y.astype(np.float32)

# ─────────────────────────────────────────────────────────────
# Hum filter — mains-frequency notch, for ground-loop/pickup hum
# ─────────────────────────────────────────────────────────────

class HumFilter:
    """Cascaded notch filters at the mains frequency and its next two
    harmonics (60/120/180 Hz, or 50/100/150 Hz), to knock down ground-loop
    or single-coil-pickup hum without touching the rest of the guitar's
    spectrum. Applied to the raw input, ahead of everything else, so the
    tuner and every downstream effect see the cleaned-up signal too.
    Falls back to a silent no-op if scipy isn't installed."""
    def __init__(self, sr=SAMPLE_RATE):
        self.sr   = sr
        self.on   = False
        self.base = 60.0     # 60 Hz (US/Japan) or 50 Hz (most of the rest)
        self._sections = []
        self._build()

    def _build(self):
        self._sections = []
        if not HAS_SCIPY:
            return
        for h in (1, 2, 3):
            f0 = self.base * h
            if f0 >= self.sr / 2 - 50:
                break
            b, a = spsig.iirnotch(f0, 25.0, self.sr)
            self._sections.append([b, a, np.zeros(2)])

    def set_base(self, hz):
        self.base = float(hz)
        self._build()

    def process(self, x):
        if not self.on or not self._sections:
            return x
        y = x.astype(np.float64)
        for sect in self._sections:
            b, a, zi = sect
            y, zi2 = spsig.lfilter(b, a, y, zi=zi)
            sect[2] = zi2
        return y.astype(np.float32)

# ─────────────────────────────────────────────────────────────
# IR convolution (overlap-add)
# ─────────────────────────────────────────────────────────────

def _next_fast_len(n):
    """Smallest 5-smooth integer (only 2/3/5 prime factors) >= n. numpy's
    FFT can be an order of magnitude slower at a size with even one large
    prime factor than at a nearby smooth size — measured directly on a
    real-world IR whose natural convolution length (block + IR - 1)
    factored to include a prime of 1861: 5.8ms/call at that exact size vs
    0.56ms/call at the nearest 5-smooth size, a >10x difference that alone
    was enough to blow the real-time budget and sound like dropped audio."""
    if n <= 1: return 1
    best = None
    p5 = 1
    while p5 < n * 2:
        p35 = p5
        while p35 < n * 2:
            p235 = p35
            while p235 < n:
                p235 *= 2
            if best is None or p235 < best:
                best = p235
            p35 *= 3
        p5 *= 5
    return best


class IRConv:
    def __init__(self):
        self.ir   = None
        self.tail = np.zeros(0, dtype=np.float32)
    def load(self, ir_data):
        ir = np.asarray(ir_data, dtype=np.float32)
        # Normalize by L1 norm (sum of |taps|), not peak. Peak-normalizing an
        # IR that was exported quiet (this app has seen real files with a
        # raw peak of ~0.004) inflates every tap by however much headroom
        # that peak had — for an IR with energy spread across many taps,
        # that can multiply the *convolution* gain far past what the peak
        # number alone suggests. L1-normalizing instead guarantees
        # |output|_inf <= |input|_inf * sum(|h|)/sum(|h|) = |input|_inf, so
        # a bounded guitar signal can't come out the other side amplified.
        s = np.sum(np.abs(ir))
        self.ir   = ir / s if s > 1e-9 else ir
        self.tail = np.zeros(len(self.ir)-1, dtype=np.float32)
        self._H     = None   # cached rfft(ir), keyed by the out_len it was built for
        self._H_len = None
    def process(self, block):
        if self.ir is None:
            return block.astype(np.float32)
        out_len  = len(block) + len(self.ir) - 1
        # Padding the FFT out to the nearest 5-smooth size (rather than the
        # exact out_len) can be an order of magnitude faster — see
        # _next_fast_len — with no change to the result, since the extra
        # zero-padding doesn't affect the first out_len samples of a linear
        # convolution; they're discarded below via the [:out_len] slice.
        fft_len = _next_fast_len(out_len)
        # The IR's own FFT never changes between calls at a fixed block
        # size — only the block does — so it only needs recomputing when
        # fft_len changes (a new IR loaded, or the block size changed),
        # not on every single block.
        if self._H is None or self._H_len != fft_len:
            h_pad = np.zeros(fft_len, dtype=np.float64)
            h_pad[:len(self.ir)] = self.ir
            self._H = np.fft.rfft(h_pad)
            self._H_len = fft_len
        x_pad = np.zeros(fft_len, dtype=np.float64)
        x_pad[:len(block)] = block
        # linear convolution via FFT
        X = np.fft.rfft(x_pad)
        full = np.fft.irfft(X*self._H, n=fft_len).astype(np.float32)[:out_len]
        # overlap-add
        out = full[:len(block)].copy()
        overlap = len(self.tail)
        add_len = min(overlap, len(block))
        out[:add_len] += self.tail[:add_len]
        new_tail_len = len(full) - len(block)
        new_tail = full[len(block):]
        if add_len < overlap:
            combined = np.zeros(max(new_tail_len, overlap-add_len), dtype=np.float32)
            combined[:overlap-add_len] += self.tail[add_len:]
            combined[:new_tail_len]    += new_tail
            self.tail = combined
        else:
            self.tail = new_tail.copy()
        return out

def _read_wav_raw(path):
    """Parse a WAV file's chunks by hand. Returns (fmt_tag, nch, sr, bits, data).

    The stdlib `wave` module refuses to open anything but plain integer PCM
    (format code 1) — it raises 'unknown format' for IEEE-float WAV (format
    code 3) and for WAVE_FORMAT_EXTENSIBLE headers, both of which real IR
    captures and DAW exports use often enough to matter. This walks the
    RIFF chunk list directly (skipping any chunk it doesn't need, e.g. a
    'fact' or 'bext' chunk some exporters add ahead of 'data') so those
    files load instead of erroring out."""
    import struct
    with open(path, 'rb') as f:
        riff = f.read(12)
        if riff[:4] != b'RIFF' or riff[8:12] != b'WAVE':
            raise ValueError('Not a RIFF/WAVE file')
        fmt_tag = nch = sr = bits = None
        data = None
        while True:
            hdr = f.read(8)
            if len(hdr) < 8:
                break
            cid, csize = hdr[:4], struct.unpack('<I', hdr[4:8])[0]
            body = f.read(csize)
            if csize % 2 == 1:
                f.read(1)  # chunks are word-aligned; skip the pad byte
            if cid == b'fmt ':
                fmt_tag, nch, sr = struct.unpack('<HHI', body[:8])
                bits = struct.unpack('<H', body[14:16])[0]
                if fmt_tag == 0xFFFE and len(body) >= 26:
                    # WAVE_FORMAT_EXTENSIBLE: the real format code is the
                    # first two bytes of the sub-format GUID at offset 24
                    fmt_tag = struct.unpack('<H', body[24:26])[0]
            elif cid == b'data':
                data = body
    if fmt_tag is None or data is None:
        raise ValueError('WAV file is missing a fmt or data chunk')
    return fmt_tag, nch, sr, bits, data


def write_wav_mono(path, arr, sr=SAMPLE_RATE):
    """Write a mono float array (range ~[-1, 1]) to a 16-bit PCM WAV file
    using the stdlib wave module — no extra dependency, and every DAW
    reads plain 16-bit PCM without question."""
    import wave as _wave
    pcm = (np.clip(arr, -1.0, 1.0) * 32767.0).astype('<i2')
    with _wave.open(str(path), 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def _decode_wav(path):
    """Decode a WAV file to (interleaved float64 samples, channels, sample
    rate). Supports 8/16/24/32-bit integer PCM and 32/64-bit float WAV,
    including WAVE_FORMAT_EXTENSIBLE headers."""
    fmt_tag, nch, sr, bits, raw = _read_wav_raw(path)
    sw = bits // 8
    total_samples = len(raw) // sw

    if fmt_tag == 3:  # IEEE float
        if sw == 4:
            arr = np.frombuffer(raw, dtype='<f4', count=total_samples).astype(np.float64)
        elif sw == 8:
            arr = np.frombuffer(raw, dtype='<f8', count=total_samples).astype(np.float64)
        else:
            raise ValueError(f"Unsupported float WAV bit depth: {bits}")
    elif fmt_tag == 1:  # integer PCM
        if sw == 1:
            # 8-bit unsigned PCM — centre at 128
            arr = (np.frombuffer(raw, dtype=np.uint8, count=total_samples)
                     .astype(np.float64) - 128.0) / 128.0
        elif sw == 2:
            arr = np.frombuffer(raw, dtype='<i2', count=total_samples).astype(np.float64) / 32768.0
        elif sw == 3:
            # 24-bit PCM — no native numpy dtype; unpack manually
            # Pad each 3-byte sample to 4 bytes (little-endian, sign-extend)
            raw_arr = np.frombuffer(raw, dtype=np.uint8, count=total_samples*3).reshape(-1, 3)
            padded = np.zeros((total_samples, 4), dtype=np.uint8)
            padded[:, :3] = raw_arr
            # Sign-extend: if high bit of byte 2 is set, byte 3 = 0xFF
            padded[:, 3] = np.where(raw_arr[:, 2] & 0x80, 0xFF, 0x00)
            arr = padded.view('<i4').reshape(-1).astype(np.float64) / 2147483648.0
        elif sw == 4:
            arr = np.frombuffer(raw, dtype='<i4', count=total_samples).astype(np.float64) / 2147483648.0
        else:
            raise ValueError(f"Unsupported WAV sample width: {sw} bytes. "
                             f"Expected 8, 16, 24, or 32-bit PCM.")
    else:
        raise ValueError(f"Unsupported WAV format code: {fmt_tag} "
                         f"(only integer PCM and IEEE float are supported)")

    return arr, nch, sr

def load_ir(path):
    """Load a WAV file as an impulse response. Returns (ir_array, name)."""
    arr, nch, sr = _decode_wav(path)

    # Take left channel only if stereo/multi-channel
    if nch > 1:
        arr = arr[::nch]

    # Resample if needed (linear interp — fine for IR convolution)
    if sr != SAMPLE_RATE:
        new_len = int(len(arr) * SAMPLE_RATE / sr)
        arr = np.interp(np.linspace(0, len(arr)-1, new_len),
                        np.arange(len(arr)), arr)

    name = os.path.splitext(os.path.basename(path))[0]
    return arr.astype(np.float32), name

# Noise gate smoothing: how fast it opens when the signal rises above the
# threshold and closes when it falls below. These are time constants, so the
# per-block coefficient is derived from the block length — a per-sample
# coefficient applied once per block (as this used to be) stretches the 3 ms
# open into most of a second and the 60 ms close into many seconds.
GATE_ATTACK_S  = 0.003
GATE_RELEASE_S = 0.060

def gate_step(att, is_open, frames, sr=SAMPLE_RATE):
    """Advance the gate's smoothed gain by one block. Returns (new_att,
    ramp) where `ramp` is the per-sample gain to multiply the block by,
    sliding from the old value to the new one so block edges don't click."""
    tau = GATE_ATTACK_S if is_open else GATE_RELEASE_S
    new = att + (1.0 - math.exp(-frames / (sr * tau))) * ((1.0 if is_open else 0.0) - att)
    return new, np.linspace(att, new, frames, dtype=np.float32)


# Smart gate defaults (the "Smart" mode of the Noise Gate; see SmartGate)
SMART_GATE_RANGE_DB   = 60.0    # how far it pulls the signal down when closed
SMART_GATE_RELEASE_MS = 120.0
SMART_GATE_HOLD_MS    = 30.0
SMART_GATE_HUSH       = 0.5     # 0 = a plain gate, 1 = a long, gentle fade into the noise floor


class SmartGate:
    """The "Smart" noise gate. It differs from the standard one in four ways:
    it opens at the threshold but only closes once the level has fallen 6 dB
    below it (so a note decaying through the threshold does not flutter),
    it holds open for a short time after the level drops, it can close to a
    chosen depth instead of always to silence, and below the threshold the
    'hush' control fades the sound down along its own level as a gentle
    downward expander rather than chopping it. Level is read from a short
    smoothed power average in 64-sample steps, so the timing does not depend
    on the audio block size. State is carried between blocks."""
    STEP = 64

    def __init__(self, sr=SAMPLE_RATE):
        self.sr = sr
        self.open = False
        self.hold = 0.0         # seconds of hold left
        self.gain = 0.0         # current smoothed gain
        self.power = 0.0        # smoothed signal power

    def process(self, x, thr, range_db=SMART_GATE_RANGE_DB, release_ms=SMART_GATE_RELEASE_MS,
                hold_ms=SMART_GATE_HOLD_MS, hush=SMART_GATE_HUSH):
        n = len(x)
        if n == 0:
            return x
        sr, step = self.sr, self.STEP
        floor = 10.0 ** (-max(0.0, range_db) / 20.0)
        hush = max(0.0, min(1.0, hush))
        a_pow = 1.0 - math.exp(-step / (sr * 0.008))                       # 8 ms level averaging
        a_up = 1.0 - math.exp(-step / (sr * 0.002))                        # 2 ms to open
        a_dn = 1.0 - math.exp(-step / (sr * max(0.005, release_ms / 1000.0)))
        thr_lo = thr * 0.5                                                 # closes 6 dB below where it opens
        xf = np.asarray(x, dtype=np.float32)
        gains = np.empty(n, dtype=np.float32)
        g = self.gain
        for lo in range(0, n, step):
            seg = xf[lo:lo + step]
            m = len(seg)
            self.power += a_pow * (float(np.mean(seg * seg)) - self.power)
            lvl = math.sqrt(max(self.power, 0.0))
            if lvl >= thr:
                self.open = True
                self.hold = hold_ms / 1000.0
            elif lvl < thr_lo and self.open:
                self.hold -= m / sr
                if self.hold <= 0.0:
                    self.open = False
            if self.open:
                target = 1.0
            elif hush > 0.0 and thr_lo > 0:
                # closed, but the sound is still falling through the quiet part: instead of dropping straight
                # to the floor, follow the level down (gain = (level / close point) ** (1 + 3 * hush)), so a
                # dying note fades into the noise rather than being chopped off
                target = max(floor, hush * min(1.0, lvl / thr_lo) ** (1.0 + 3.0 * hush))
            else:
                target = floor
            g_new = g + (a_up if target > g else a_dn) * (target - g)
            gains[lo:lo + m] = np.linspace(g, g_new, m, dtype=np.float32)
            g = g_new
        self.gain = g
        return xf * gains

# ─────────────────────────────────────────────────────────────
# Level matching — measure a profile's loudness offline
# ─────────────────────────────────────────────────────────────

# RMS level (dBFS) that "Match level" aims every profile's output at.
LEVEL_MATCH_TARGET_DB = -18.0
# Output peaks are kept at least this far under full scale when matching,
# so a profile that is quiet but spiky isn't pushed into the final clip.
LEVEL_MATCH_PEAK_CEIL_DB = -1.0
# Slider range of Output Gain, which match results are clamped to. Wide on
# the top end because a quiet amp capture behind an L1-normalized cab IR can
# land 40+ dB under a hotter one; the gain is applied after the cab, so it
# scales signal and noise together and costs nothing in signal-to-noise.
OUT_GAIN_RANGE_DB = (-24.0, 42.0)
# Master Volume slider range (global, not saved in profiles).
MASTER_RANGE_DB = (-40.0, 6.0)

def _pluck_chord(freqs, seconds, sr=SAMPLE_RATE, strum=0.012, peak=0.25):
    """Karplus-Strong plucked-string chord, strummed, normalized to `peak`
    — a stand-in for a guitar signal at a typical interface input level."""
    n_total = int(seconds * sr)
    out = np.zeros(n_total, dtype=np.float64)
    rng = np.random.default_rng(7)         # fixed seed: measurements repeat
    for k, f in enumerate(freqs):
        n = int(round(sr / f))
        buf = rng.uniform(-1.0, 1.0, n)
        y = np.empty(n_total)
        pos = 0
        while pos < n_total:
            m = min(n, n_total - pos)
            y[pos:pos + m] = buf[:m]
            buf = 0.4985 * (buf + np.roll(buf, 1))
            pos += n
        off = int(k * strum * sr)
        out[off:] += y[:n_total - off]
    out *= peak / max(1e-9, float(np.max(np.abs(out))))
    return out.astype(np.float32)

class OfflineChain:
    """A private, GUI-free copy of the whole signal chain described by a
    profile dict — hum filter, pre-amp pedals, input gain, noise gate, NAM,
    cab IR, EQ, post-amp pedals — fed block by block, in the same order as
    AmpProcessor._cb. Output Gain is NOT applied (callers do that), so one
    chain serves both level matching and re-amping. It owns all its state,
    so it never touches the live audio stream."""
    def __init__(self, data, sr=SAMPLE_RATE):
        pd = data.get('pedals', {})
        self.pedals = PedalChain(sr)
        order = normalize_order(pd.get('order'))
        if order is not None:
            self.pedals.order = order
        for f in PEDAL_PROFILE_FIELDS:
            if f != 'order' and f in pd:
                setattr(self.pedals, f, pd[f])
        self.pedals.mute = False

        self.hum = HumFilter(sr)
        self.hum.on = bool(data.get('hum_on', False))
        self.hum.set_base(float(data.get('hum_base_hz', 60.0)))

        self.nam = None
        nam_path = data.get('nam_path')
        if nam_path and os.path.exists(nam_path):
            self.nam, _ = load_nam(nam_path)
        self.ir = None
        ir_paths = data.get('ir_paths') or []
        ir_active = data.get('ir_active', -1)
        if (isinstance(ir_active, int) and 0 <= ir_active < len(ir_paths)
                and ir_paths[ir_active] and os.path.exists(ir_paths[ir_active])):
            self.ir = IRConv()
            self.ir.load(load_ir(ir_paths[ir_active])[0])
        self.eq = None
        if data.get('eq_on', True):
            self.eq = BiquadState(sr)
            for i, g in enumerate(data.get('eq_band_gains', [])[:len(self.eq.bands)]):
                self.eq.set_gain(i, float(g))
            self.eq.set_level(float(data.get('eq_level', 0.0)))

        self.in_gain  = float(data.get('in_gain', 1.0))
        self.gate_thr = max(1e-9, float(data.get('gate_threshold', 0.01)))
        self.sr = sr
        self._gate_att = 0.0
        # profiles saved before the Smart mode existed have none of these: standard gate
        self.gate_mode    = 'smart' if data.get('gate_mode') == 'smart' else 'standard'
        self.gate_range   = float(data.get('gate_range', SMART_GATE_RANGE_DB))
        self.gate_release = float(data.get('gate_release', SMART_GATE_RELEASE_MS))
        self.gate_hold    = float(data.get('gate_hold', SMART_GATE_HOLD_MS))
        self.gate_hush    = float(data.get('gate_hush', SMART_GATE_HUSH))
        self._smart_gate  = SmartGate(sr)

    def process(self, raw, bpm=120):
        """One block of mono float32 in, one block out (same length)."""
        n = len(raw)
        x = self.hum.process(np.ascontiguousarray(raw, dtype=np.float32))
        x = self.pedals.process(x, metro_bpm=bpm)
        x = x * self.in_gain
        if self.gate_mode == 'smart':
            x = self._smart_gate.process(x, self.gate_thr, self.gate_range, self.gate_release,
                                         self.gate_hold, self.gate_hush)
        else:
            self._gate_att, ramp = gate_step(self._gate_att,
                                             float(np.sqrt(np.mean(x ** 2))) >= self.gate_thr, n, self.sr)
            x = x * ramp
        if self.nam is not None:
            x = self.nam.process(x)
            p = float(np.max(np.abs(x))) if x.size else 0.0
            if p > 1.5:
                x = np.tanh(x / p)
        if self.ir is not None:
            x = self.ir.process(x)
        if self.eq is not None:
            x = self.eq.process(x)
        x = self.pedals.process_post(x, metro_bpm=bpm)
        return np.asarray(x, dtype=np.float32)[:n]

def measure_profile_level(data, sr=SAMPLE_RATE, block=512):
    """Run a synthetic playing signal (two chords and a single note)
    through the whole signal chain described by a profile dict and return
    (rms_db, peak_db) of the result BEFORE Output Gain. Works without the
    GUI and never touches the live audio stream's state."""
    chain = OfflineChain(data, sr)
    events = [_pluck_chord([82.41, 123.47, 164.81, 207.65, 246.94, 329.63], 1.6, sr),
              _pluck_chord([110.0, 164.81, 220.0], 1.6, sr),
              _pluck_chord([246.94], 1.6, sr)]
    gap = np.zeros(int(0.5 * sr), dtype=np.float32)
    power, peak = [], 0.0
    for ev in events:
        sig = np.concatenate([ev, gap])
        y = np.concatenate([chain.process(sig[i:i + block])
                            for i in range(0, len(sig), block)])
        win = y[int(0.05 * sr):int(1.3 * sr)]       # sustained part of the note
        power.append(float(np.mean(win.astype(np.float64) ** 2)))
        # 99.9th percentile, not the absolute max: a pluck's first few
        # milliseconds are a spike far above the rest and would otherwise
        # dictate the gain of every clean profile.
        peak = max(peak, float(np.percentile(np.abs(y), 99.9)))
    rms_db  = 10.0 * math.log10(max(1e-14, float(np.mean(power))))
    peak_db = 20.0 * math.log10(max(1e-7, peak))
    return rms_db, peak_db

def suggest_out_gain_db(rms_db, peak_db, target_db=LEVEL_MATCH_TARGET_DB):
    """Output Gain (dB) that brings a measured chain to `target_db` RMS.
    Returns (gain_db, note) — `note` is '' normally, or says why the result
    fell short of the target (peak ceiling or slider range)."""
    gain = target_db - rms_db
    note = ''
    if peak_db + gain > LEVEL_MATCH_PEAK_CEIL_DB:
        gain = LEVEL_MATCH_PEAK_CEIL_DB - peak_db
        note = 'limited by peaks'
    lo, hi = OUT_GAIN_RANGE_DB
    if gain < lo or gain > hi:
        gain = min(max(gain, lo), hi)
        note = 'limited by Output Gain range'
    return gain, note

# ─────────────────────────────────────────────────────────────
# Recording and re-amping
# ─────────────────────────────────────────────────────────────

class FloatWavWriter:
    """Streaming mono 32-bit float WAV writer. The stdlib wave module only
    writes integer PCM, and float is what a take needs: a loud pass can't
    clip inside the file, and every DAW reads it. The header's length
    fields are re-patched about once per second of audio, so even a take
    cut short by a crash or power loss is a valid, openable file."""
    HEADER_BYTES = 56

    def __init__(self, path, sr=SAMPLE_RATE):
        self.path = str(path)
        self.sr = int(sr)
        self.frames = 0
        self._last_patch = 0
        self._f = open(self.path, 'wb')
        self._f.write(b'RIFF' + (0).to_bytes(4, 'little') + b'WAVE')
        self._f.write(b'fmt ' + (16).to_bytes(4, 'little')
                      + (3).to_bytes(2, 'little')            # IEEE float
                      + (1).to_bytes(2, 'little')            # mono
                      + self.sr.to_bytes(4, 'little')
                      + (self.sr * 4).to_bytes(4, 'little')
                      + (4).to_bytes(2, 'little')
                      + (32).to_bytes(2, 'little'))
        self._f.write(b'fact' + (4).to_bytes(4, 'little') + (0).to_bytes(4, 'little'))
        self._f.write(b'data' + (0).to_bytes(4, 'little'))
        self._patch()

    def _patch(self):
        data_bytes = self.frames * 4
        pos = self._f.tell()
        self._f.seek(4);  self._f.write((self.HEADER_BYTES - 8 + data_bytes).to_bytes(4, 'little'))
        self._f.seek(44); self._f.write(self.frames.to_bytes(4, 'little'))
        self._f.seek(52); self._f.write(data_bytes.to_bytes(4, 'little'))
        self._f.seek(pos)
        self._f.flush()
        self._last_patch = self.frames

    def write(self, block):
        a = np.asarray(block, dtype='<f4')
        self._f.write(a.tobytes())
        self.frames += len(a)
        if self.frames - self._last_patch >= self.sr:
            self._patch()

    def close(self):
        if self._f is not None:
            try:
                self._patch()
            finally:
                self._f.close()
                self._f = None


class Recorder:
    """Records the amp's output (and, optionally, the raw dry input) to
    mono 32-bit float WAV files. push() is called from the audio callback
    and only copies the blocks into a bounded queue; a separate writer
    thread does all the disk work, so recording can't glitch the audio. If
    the disk ever falls behind far enough to fill the queue, blocks are
    dropped and counted rather than blocking the audio thread."""
    def __init__(self, wet_path, dry_path=None, include_looper=False,
                 sr=SAMPLE_RATE, queue_blocks=4000):
        self.wet_path = str(wet_path)
        self.dry_path = str(dry_path) if dry_path else None
        self.include_looper = include_looper
        self.sr = sr
        self.pushed = 0            # frames accepted from the audio thread
        self.dropped = 0           # blocks lost because the writer fell behind
        self.error = None          # message if the disk write failed
        self.active = True
        self._q = queue.Queue(maxsize=queue_blocks)
        self._wet = FloatWavWriter(self.wet_path, sr)
        self._dry = FloatWavWriter(self.dry_path, sr) if self.dry_path else None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    @property
    def seconds(self):
        return self.pushed / self.sr

    def push(self, wet, dry):
        """Audio thread. `wet`/`dry` are float32 blocks of equal length."""
        if not self.active:
            return
        try:
            self._q.put_nowait((wet.copy(), dry.copy() if self._dry is not None else None))
            self.pushed += len(wet)
        except queue.Full:
            self.dropped += 1

    def _run(self):
        while True:
            item = self._q.get()
            if item is None:
                return
            if self.error:
                continue                       # keep draining; the take is already lost
            try:
                self._wet.write(item[0])
                if self._dry is not None and item[1] is not None:
                    self._dry.write(item[1])
            except Exception as e:             # disk full, folder removed, ...
                self.error = str(e)

    def stop(self):
        """Finish the files and return the recorded length in seconds."""
        self.active = False
        self._q.put(None)
        self._thread.join(timeout=15)
        for w in (self._wet, self._dry):
            if w is not None:
                try: w.close()
                except Exception as e: self.error = self.error or str(e)
        return self._wet.frames / self.sr


def _resample(x, sr_from, sr_to):
    """Resample a mono float array. Polyphase when scipy is available;
    otherwise plain linear interpolation (fine for a rough re-amp)."""
    if int(sr_from) == int(sr_to) or len(x) == 0:
        return np.asarray(x, dtype=np.float32)
    if HAS_SCIPY:
        g = math.gcd(int(sr_from), int(sr_to))
        return spsig.resample_poly(x, int(sr_to) // g, int(sr_from) // g).astype(np.float32)
    n = int(len(x) * sr_to / sr_from)
    return np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x).astype(np.float32)

def read_audio_mono(path):
    """Read any WAV (8/16/24/32-bit PCM or float, mono or multichannel,
    any sample rate) as (mono float32 array, sample rate). Multichannel
    files are averaged to mono."""
    arr, nch, sr = _decode_wav(path)
    if nch > 1:
        arr = arr[:len(arr) // nch * nch].reshape(-1, nch).mean(axis=1)
    return arr.astype(np.float32), int(sr)

def _load_tankg_api(search_dirs=None):
    """The optional Tank-G tab. Looks for a `tankg-bridge` folder next to the
    app (or next to the .exe) and loads its tankg_api.py. That folder holds the
    code that talks to a Tank-G pedal running the UltraRig firmware; it is a
    separate, personal-use add-on (its licence differs from SoloTone's), so
    SoloTone neither ships nor requires it. Returns the module, or None."""
    import importlib.util
    if search_dirs is None:
        search_dirs = [pathlib.Path(__file__).resolve().parent / 'tankg-bridge']
        if getattr(sys, 'frozen', False):
            search_dirs.insert(0, pathlib.Path(sys.executable).resolve().parent / 'tankg-bridge')
    for d in search_dirs:
        f = pathlib.Path(d) / 'tankg_api.py'
        if not f.is_file():
            continue
        try:
            spec = importlib.util.spec_from_file_location('tankg_api', f)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
        except Exception:
            return None
    return None

def _load_ms50g_export():
    """The optional MS-50G export. Looks for an `ms50g-bridge` folder next to the app (or the .exe) and loads its
    ms50g_export.py, which writes a profile's amp and cab as Zoom .ZDL effect files. Without the folder the Library has no
    export button. Returns the module, or None."""
    import importlib.util
    dirs = [pathlib.Path(__file__).resolve().parent / 'ms50g-bridge']
    if getattr(sys, 'frozen', False):
        dirs.insert(0, pathlib.Path(sys.executable).resolve().parent / 'ms50g-bridge')
    for d in dirs:
        f = pathlib.Path(d) / 'ms50g_export.py'
        if not f.is_file():
            continue
        try:
            spec = importlib.util.spec_from_file_location('ms50g_export', f)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
        except Exception:
            return None
    return None

def ir_to_48k_mono(path):
    """Cab IR as mono float32 at 48 kHz (what the Tank-G wants)."""
    data, sr = read_audio_mono(path)
    return _resample(data, sr, 48000)

REAMP_TAIL_SECONDS = 2.0       # silence appended so reverb/delay tails finish
REAMP_NORMALIZE_PEAK_DB = -12.0

def reamp_render(data, audio, sr_in, normalize=False, progress=None, cancel=None,
                 block=512):
    """Run a recorded signal through the chain a profile dict describes.
    Returns (processed mono float32, its sample rate) — back at `sr_in`
    when scipy can resample, else at SAMPLE_RATE — or None if `cancel` (a
    threading.Event) fired. Output Gain is applied, Master Volume is not.
    `normalize` rescales the input peak to REAMP_NORMALIZE_PEAK_DB first,
    since the amp's response depends on how hard it is driven and DI files
    vary in level."""
    x = _resample(audio, sr_in, SAMPLE_RATE)
    if normalize:
        pk = float(np.max(np.abs(x))) if len(x) else 0.0
        if pk > 1e-9:
            x = x * (10 ** (REAMP_NORMALIZE_PEAK_DB / 20.0) / pk)
    x = np.concatenate([x, np.zeros(int(REAMP_TAIL_SECONDS * SAMPLE_RATE), dtype=np.float32)])
    chain = OfflineChain(data)
    out_gain = float(data.get('out_gain', 1.0))
    outs = []
    for i in range(0, len(x), block):
        if cancel is not None and cancel.is_set():
            return None
        outs.append(chain.process(x[i:i + block]) * out_gain)
        if progress is not None:
            progress(min(1.0, (i + block) / len(x)))
    y = np.concatenate(outs) if outs else np.zeros(0, dtype=np.float32)
    sr_out = SAMPLE_RATE
    if HAS_SCIPY and int(sr_in) != SAMPLE_RATE:
        y = _resample(y, SAMPLE_RATE, sr_in)
        sr_out = int(sr_in)
    return y.astype(np.float32), sr_out

def unique_path(path):
    """`path`, or `name (2).ext`, `name (3).ext`... if it already exists —
    a take or render never overwrites an earlier file."""
    p = pathlib.Path(path)
    if not p.exists():
        return p
    for i in range(2, 10000):
        q = p.with_name(f'{p.stem} ({i}){p.suffix}')
        if not q.exists():
            return q
    return p

def safe_filename(name):
    """A profile name made safe for use inside a file name."""
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', '', name).strip(' .') or 'SoloTone'

def open_with_default_app(path):
    """Open a file in whatever the OS has associated with it (Audacity,
    Audition, any DAW — whatever the user has set for .wav)."""
    import subprocess
    try:
        if sys.platform == 'win32':
            os.startfile(str(path))
        elif sys.platform == 'darwin':
            subprocess.Popen(['open', str(path)])
        else:
            subprocess.Popen(['xdg-open', str(path)])
        return True
    except Exception:
        return False

def reveal_in_file_manager(path):
    """Show a file selected in Explorer/Finder (or just open its folder)."""
    import subprocess
    try:
        if sys.platform == 'win32':
            subprocess.Popen(['explorer', f'/select,{os.path.normpath(str(path))}'])
        elif sys.platform == 'darwin':
            subprocess.Popen(['open', '-R', str(path)])
        else:
            subprocess.Popen(['xdg-open', str(pathlib.Path(path).parent)])
        return True
    except Exception:
        return False

# ─────────────────────────────────────────────────────────────
# Metronome engine
# ─────────────────────────────────────────────────────────────

class Metronome:
    """Click-track engine.

    Two operating modes:
      Standalone — owns an OutputStream (used when amp is not running).
      Shared     — pull() is called by AmpProcessor._cb each block; no
                   separate stream is opened, so the output device is not
                   double-claimed.

    pull(frames) is the core: it schedules clicks into the circular mix
    buffer and returns a float32 block ready to add to any output mix.
    """
    def __init__(self, beat_q):
        self.beat_q  = beat_q
        self.sr      = SAMPLE_RATE
        self.bpm     = 120
        self.bpm_m   = 4
        self.subdiv  = 1
        self.volume  = 0.7
        self.mute    = False   # silences click audio only — beat_q keeps firing
        self.lock    = threading.Lock()
        self.stream  = None
        self.running = False
        self.shared  = False   # True when driven by amp callback
        self.amp     = None    # set by App.__init__
        self.sounds  = build_kit('Classic Beep')
        self.mix_len = int(SAMPLE_RATE * 3.0)
        self.mix_buf = np.zeros(self.mix_len, dtype=np.float32)
        self.rpos    = 0
        self._reset()

    def set_kit(self, name):
        k = build_kit(name)
        with self.lock: self.sounds = k

    def _reset(self):
        self.beat     = 0
        self.next_off = 0.0
        self.mix_buf[:] = 0.0
        self.rpos = 0

    def _spe(self):
        return (60.0 / max(1, self.bpm) / self.subdiv) * self.sr

    def _mix_in(self, seg, pos):
        n = min(len(seg), self.mix_len)
        seg = seg[:n]
        end = pos + n
        if end <= self.mix_len:
            self.mix_buf[pos:end] += seg
        else:
            f = self.mix_len - pos
            self.mix_buf[pos:] += seg[:f]
            self.mix_buf[:n-f] += seg[f:]

    def pull(self, frames):
        """Generate and return the next `frames` samples of click audio.
        Called either from _cb (standalone) or from AmpProcessor._cb (shared).
        Must be called with self.lock already held OR from _cb which acquires it.
        This version acquires its own lock — safe from both call sites."""
        with self.lock:
            spe = self._spe()
            o   = self.next_off
            while o < frames:
                oi   = int(round(o))
                si   = self.beat % self.subdiv
                bi   = (self.beat // self.subdiv) % self.bpm_m
                main = si == 0
                kind = ('accent' if bi == 0 else 'main') if main else 'sub'
                if not self.mute:
                    seg = self.sounds[kind] * self.volume
                    self._mix_in(seg, (self.rpos + oi) % self.mix_len)
                if main:
                    try: self.beat_q.put_nowait(bi)
                    except queue.Full: pass
                self.beat += 1; o += spe
            self.next_off = o - frames
            end = self.rpos + frames
            if end <= self.mix_len:
                chunk = self.mix_buf[self.rpos:end].copy()
                self.mix_buf[self.rpos:end] = 0.0
            else:
                f = self.mix_len - self.rpos
                chunk = np.concatenate((self.mix_buf[self.rpos:],
                                        self.mix_buf[:frames - f]))
                self.mix_buf[self.rpos:] = 0.0
                self.mix_buf[:frames - f] = 0.0
            self.rpos = (self.rpos + frames) % self.mix_len
        np.clip(chunk, -1.0, 1.0, out=chunk)
        return chunk

    def _cb(self, out, frames, *_):
        # Standalone mode only — amp not running
        chunk = self.pull(frames)
        out[:, 0] = chunk

    def start(self):
        if sd is None or self.running: return
        self._reset()
        # If the amp is already running, share its output stream
        if self.amp is not None and self.amp.running:
            self.shared  = True
            self.running = True
            return
        self.shared  = False
        self.running = True
        self.stream  = sd.OutputStream(samplerate=self.sr, channels=1,
                                        blocksize=512, callback=self._cb)
        self.stream.start()

    def stop(self):
        self.running = False
        self.shared  = False
        if self.stream:
            try: self.stream.stop(); self.stream.close()
            except: pass
            self.stream = None

# ─────────────────────────────────────────────────────────────
# Tuner engine
# ─────────────────────────────────────────────────────────────

class Tuner:
    """Chromatic pitch detector.

    Two operating modes:
      Standalone — opens its own InputStream (used when amp is not running).
      Shared     — fed by AmpProcessor._cb via feed(); no second stream opened.

    The amp callback calls feed() with the raw pre-gain input block every
    time it runs, so switching to the Tuner tab while the amp is running
    works seamlessly with no device-conflict errors.
    """
    def __init__(self):
        # 12288 samples (~278ms at 44.1kHz) instead of the previous 8192
        # (~186ms) — a low string like Drop A1 (55Hz) only gets ~10 full
        # cycles in the old window, which isn't much margin for a stable
        # autocorrelation peak; this gives it ~15.
        self.buf     = np.zeros(12288, dtype=np.float32)
        self.lock    = threading.Lock()
        self.stream  = None
        self.running = False
        self.shared  = False   # True when driven by amp callback
        self.device  = None
        self.fmin    = 40.0    # detection floor — lowered to 24 Hz in bass mode
        self.fmax    = 1500.0  # detection ceiling — lowered to 600 Hz in bass mode
        self._hist   = []      # recent detected freqs, for median smoothing
        # Reference back to the amp, set by App.__init__
        self.amp     = None

    def feed(self, block):
        """Called from AmpProcessor._cb with the raw input block (float32 1-D).
        Safe to call from the audio thread — uses the same lock as pitch()."""
        if not self.running: return
        n = len(block)
        with self.lock:
            self.buf = np.roll(self.buf, -n)
            self.buf[-n:] = block

    def _cb(self, data, frames, *_):
        # Used only in standalone mode (amp not running)
        with self.lock:
            self.buf = np.roll(self.buf, -frames)
            self.buf[-frames:] = data[:,0]

    def pitch(self):
        with self.lock: d = self.buf.copy()
        base = self.amp.hum.base if self.amp is not None else 60.0
        d = remove_mains_hum(d, base, SAMPLE_RATE)
        f = autocorrelate_pitch(d, SAMPLE_RATE, fmin=self.fmin, fmax=self.fmax)
        if f is None:
            self._hist.clear()
            return None
        # Median of the last few readings rejects a single spurious frame
        # (e.g. an isolated octave error, more common on low/wound strings
        # with lower fundamental-to-harmonic energy ratios) without adding
        # much perceptible lag — a genuine, sustained note still converges
        # in a couple of poll cycles.
        self._hist.append(f)
        if len(self._hist) > 4:
            self._hist.pop(0)
        return float(np.median(self._hist))

    def start(self):
        """Start the tuner. If the amp is already running on the same (or
        default) device, reuse its input stream instead of opening a new one."""
        if sd is None or self.running: return
        # Check whether the amp is running — if so, go shared
        if self.amp is not None and self.amp.running:
            self.shared  = True
            self.running = True
            return
        # Standalone mode
        self.shared  = False
        self.running = True
        try:
            self.stream = sd.InputStream(samplerate=SAMPLE_RATE, channels=1,
                                         blocksize=1024, callback=self._cb,
                                         device=self.device)
            self.stream.start()
        except Exception:
            self.running = False
            raise

    def stop(self):
        self.running = False
        self.shared  = False
        if self.stream:
            try: self.stream.stop(); self.stream.close()
            except: pass
            self.stream = None

# Windows exposes the same physical device once per host API it's reachable
# through (MME, DirectSound, WASAPI, WDM-KS) — left unfiltered this turns a
# handful of real devices into 30-50 near-duplicate entries. WASAPI's names
# match Windows' own Sound Settings most closely, so it's the default filter.
PREFERRED_HOST_APIS = ['Windows WASAPI', 'Windows WDM-KS', 'Windows DirectSound', 'MME']

def host_api_names():
    """Host APIs actually present on this system, our preferred ones first."""
    if sd is None: return []
    try:
        names = [h['name'] for h in sd.query_hostapis()]
    except Exception:
        return []
    ordered = [n for n in PREFERRED_HOST_APIS if n in names]
    ordered += [n for n in names if n not in ordered]
    return ordered

def _clean_device_name(name):
    """Sanitize WDM-KS's raw kernel-streaming names, e.g. turning
    'Headset (@System32\\drivers\\bthhfenum.sys,#2;%1 Hands-Free%0\\n;(soundcore  Q30))'
    into 'Headset (soundcore Q30)'. Names from other host APIs pass through
    with just whitespace normalized — they're already friendly."""
    if not name: return name
    n = re.sub(r'\s+', ' ', name.replace('\r', ' ').replace('\n', ' ')).strip()
    m = re.match(r'^(.*?)\s*\(@', n)
    if not m or not m.group(1).strip():
        return n
    prefix = m.group(1).strip()
    tail = re.search(r';\(([^)]+)\)\)?\s*$', n)
    if tail:
        label = re.sub(r'\s+', ' ', tail.group(1)).strip()
        return f'{prefix} ({label})'
    return prefix

def _is_real_device_name(name):
    """Drop the rare device that reports no name at all (e.g. 'Input ()')
    once the empty parens are stripped — but nothing else. Deciding a
    non-empty name like 'Headphones' isn't "useful enough" would be a
    guess we shouldn't make; the host-API filter above does the real work."""
    return bool(name and re.sub(r'\(\s*\)', '', name).strip())

def _list_devices(kind, host_api=None):
    """kind: 'input' or 'output'. host_api: a name from host_api_names(),
    or None for every host API (the old, noisy behavior)."""
    devs = [(None, 'System default')]
    if sd is None: return devs
    if host_api:
        # device=None means PortAudio's own default, which on Windows is the
        # MME host API no matter which API this list is filtered to. That
        # silently put "System default" on MME (high latency) while the
        # dropdown said WASAPI. Resolve it to this API's own default device.
        try:
            key = 'default_input_device' if kind == 'input' else 'default_output_device'
            for h in sd.query_hostapis():
                if h['name'] == host_api and h.get(key, -1) is not None and h.get(key, -1) >= 0:
                    devs = [(h[key], 'System default')]
                    break
        except Exception:
            pass
    chan_key = 'max_input_channels' if kind == 'input' else 'max_output_channels'
    try:
        hostapis = sd.query_hostapis()
        for i, d in enumerate(sd.query_devices()):
            if d.get(chan_key, 0) <= 0:
                continue
            h = hostapis[d['hostapi']]['name']
            if host_api and h != host_api:
                continue
            name = _clean_device_name(d['name'])
            if not _is_real_device_name(name):
                continue
            # Under "All host APIs" the same physical device is listed once
            # per API with an identical name, and the app maps a selection
            # back to a device by its label, so identical labels made the
            # choice ambiguous. Tag each one with its API in that mode.
            label = name if host_api else f"{name}  [{h.replace('Windows ', '')}]"
            devs.append((i, label))
    except Exception:
        pass
    return devs

def list_inputs(host_api=None):
    return _list_devices('input', host_api)

def list_outputs(host_api=None):
    return _list_devices('output', host_api)

# ─────────────────────────────────────────────────────────────
# MIDI controller mapping — generic CC/note "Learn" system, not tied to
# any specific hardware. A class-compliant USB-MIDI controller (tested
# against an Akai LPD8) already has a driver on every OS; the only real
# work is reading the standard Note On/Off and Control Change messages
# it sends and mapping them to SoloTone controls. Every target below is
# just a small (app, value) callable, so adding a new mappable control
# later is a one-line registry addition, the same convention
# PEDAL_PROFILE_FIELDS uses for Tone Profiles.
# ─────────────────────────────────────────────────────────────

def _midi_toggle_action(var_name, set_fn):
    """A pedal/global on-off flipped by a pad hit (Note On). Reads and
    flips the current state itself — a MIDI Note On carries no on/off
    information on its own, that's the nature of a momentary pad hit
    being used as a toggle, like a real stompbox footswitch."""
    def action(app, _value):
        var = getattr(app, var_name)
        new_val = not var.get()
        var.set(new_val)
        set_fn(app, new_val)
    # state_getter lets anything that needs to read this target's current
    # on/off state generically (LPD8 pad LED feedback) do so without a
    # target-by-target special case — same convention as nudge_getter.
    action.state_getter = lambda app: bool(getattr(app, var_name).get())
    return action

def _midi_pedal_cc_action(attr, lo, hi):
    """A pedal parameter driven by a knob (CC 0-127, normalized 0-1
    here). Writes straight to the PedalChain attribute — safe from any
    thread per this file's existing convention (plain Python attribute
    assignment is atomic), no amp.lock needed — then syncs the Pedals
    tab's own slider for that attribute, if it's currently built (the
    generic registry populated by _tab_pedals(), so this works for any
    pedal knob without a target-by-target special case)."""
    def action(app, norm):
        v = lo + (hi - lo) * norm
        setattr(app.amp.pedals, attr, v)
        app._pedal_widget_sync(attr, v)
    # nudge_range/nudge_getter let App._nudge_cc_target() step this same
    # target by a fraction of its range without a target-by-target case —
    # used by the keybind system, where a keypress is a discrete nudge
    # rather than a knob's continuous sweep.
    action.nudge_range  = (lo, hi)
    action.nudge_getter = lambda app: getattr(app.amp.pedals, attr)
    return action

def _midi_eq_band_action(band_idx, lo=-15.0, hi=15.0):
    def action(app, norm):
        v = lo + (hi - lo) * norm
        with app.amp.lock: app.amp.eq.set_gain(band_idx, v)
        if hasattr(app, 'eq_sliders'):
            app._set_knob(app.eq_sliders[band_idx], app.eq_val_vars[band_idx],
                           v, f'{v:+.0f} dB')
    action.nudge_range  = (lo, hi)
    action.nudge_getter = lambda app: app.amp.eq.bands[band_idx]['gain']
    return action

def _midi_eq_level_action(lo=-15.0, hi=15.0):
    def action(app, norm):
        v = lo + (hi - lo) * norm
        with app.amp.lock: app.amp.eq.set_level(v)
        if hasattr(app, 'eq_level_sl'):
            app._set_knob(app.eq_level_sl, app.eq_level_val, v, f'{v:+.0f} dB')
    action.nudge_range  = (lo, hi)
    action.nudge_getter = lambda app: app.amp.eq.level_db
    return action

def _midi_toggle_amp_attr_action(var_name, amp_attr, sub_obj=None):
    """Like _midi_toggle_action, but for a flag that lives on `amp` or
    amp.<sub_obj> (eq_on, hum.on) instead of amp.pedals."""
    def action(app, _value):
        var = getattr(app, var_name)
        new_val = not var.get()
        var.set(new_val)
        target = getattr(app.amp, sub_obj) if sub_obj else app.amp
        setattr(target, amp_attr, new_val)
    action.state_getter = lambda app: bool(getattr(app, var_name).get())
    return action

def _midi_gain_action(amp_attr, lo_db, hi_db, slider_attr=None, val_attr=None):
    def action(app, norm):
        db = lo_db + (hi_db - lo_db) * norm
        setattr(app.amp, amp_attr, 10 ** (db / 20.0))
        if slider_attr and hasattr(app, slider_attr):
            app._set_knob(getattr(app, slider_attr), getattr(app, val_attr),
                           db, f'{db:+.1f} dB')
    action.nudge_range  = (lo_db, hi_db)
    action.nudge_getter = lambda app: 20.0 * math.log10(max(1e-9, getattr(app.amp, amp_attr)))
    return action

def _midi_gate_action(lo=0.0, hi=60.0):
    # Gate slider domain is 0-60 representing -dBFS (see App._set_gate).
    def action(app, norm):
        v = lo + (hi - lo) * norm
        app.amp.gate_thr = 10 ** (-v / 20.0)
        if hasattr(app, 'gate_sl'):
            app._set_knob(app.gate_sl, app.gate_val, v, f'{-v:.0f} dBFS')
    action.nudge_range  = (lo, hi)
    action.nudge_getter = lambda app: -20.0 * math.log10(max(1e-9, app.amp.gate_thr))
    return action

def _midi_ir_blend_action(lo=0.0, hi=100.0):
    def action(app, norm):
        v = lo + (hi - lo) * norm
        app.amp.ir_blend = v / 100.0
        if hasattr(app, 'ir_blend_sl'):
            app._set_knob(app.ir_blend_sl, app.ir_blend_lbl, v,
                           f'{100-int(round(v))}% A / {int(round(v))}% B')
    action.nudge_range  = (lo, hi)
    action.nudge_getter = lambda app: app.amp.ir_blend * 100.0
    return action

def _midi_delay_time_action(lo_ms=10.0, hi_ms=2000.0):
    """delay_time is stored in seconds on PedalChain but the Delay tab's
    own slider (and its ms readout) work in milliseconds — a plain
    _midi_pedal_cc_action would either desync the underlying value or
    the on-screen slider, so this converts once, explicitly, instead of
    forcing the generic per-attr sync to assume matching units."""
    def action(app, norm):
        ms = lo_ms + (hi_ms - lo_ms) * norm
        app.amp.pedals.delay_time = ms / 1000.0
        if hasattr(app, 'dly_time_sl'):
            app._updating = True
            app.dly_time_sl.set(ms)
            app._updating = False
            app.dly_time_var.set(f'{int(ms)} ms')
    action.nudge_range  = (lo_ms, hi_ms)
    action.nudge_getter = lambda app: app.amp.pedals.delay_time * 1000.0
    return action

def _midi_wah_pos_action():
    def action(app, norm):
        app.amp.pedals.wah_pos = norm
        app._pedal_widget_sync('wah_pos', norm)
    action.nudge_range  = (0.0, 1.0)
    action.nudge_getter = lambda app: app.amp.pedals.wah_pos
    return action

def _midi_trigger_action(fn):
    def action(app, _value):
        fn(app)
    return action

# Long-press on a pedal's Enable pad (instead of a quick tap) cycles that
# pedal's emulation type, so one pad does double duty: tap = on/off,
# hold = next voicing. Pedals with no "type" of their own (Compressor,
# Reverb, Tuner Mute) simply aren't in here — long-press on those pads
# just does nothing extra.
PEDAL_MODE_CYCLE = {
    'pedal_wah_on':    ('wah_mode',    ['manual', 'auto', 'envelope']),
    'pedal_rotary_on': ('rotary_speed', ['slow', 'fast', 'brake']),
    'pedal_fuzz_on':   ('fuzz_mode',   ['fuzz_face', 'tone_bender', 'big_muff']),
    'pedal_dist_on':   ('dist_mode',   ['ds1', 'rat', 'dist_plus', 'metal']),
    'pedal_od_on':     ('od_mode',     ['tubescreamer', 'klon', 'bd2', 'boost']),
    'pedal_chorus_on': ('chorus_mode', ['chorus', 'flanger', 'vibrato', 'doubler']),
    'pedal_delay_on':  ('delay_mode',  ['tape', 'digital']),
    'pedal_reverb_on': ('reverb_type', ['room', 'plate', 'spring', 'cloud', 'shimmer']),
}

# Each entry: id (stored in the mapping file), label (Settings-tab UI),
# category (grouping), kind ('cc' | 'toggle' | 'trigger'), action.
MIDI_MAPPABLE_TARGETS = [
    # ── Pedals ─────────────────────────────────────────────────
    # Every pedal's targets (on/off pad, then its knobs) are listed
    # together and in DEFAULT_PEDAL_ORDER's sequence — the same order the
    # signal actually runs through — rather than grouping all the on/off
    # toggles first and all the knobs after, so the Settings tab reads as
    # one consistent per-pedal list, top to bottom, matching the chain.
    dict(id='pedal_comp_on',   label='Compressor Enabled', category='Pedals', kind='toggle',
         action=_midi_toggle_action('comp_var', lambda app, v: setattr(app.amp.pedals, 'comp_on', v))),
    dict(id='comp_thresh',   label='Compressor Threshold', category='Pedals', kind='cc',
         action=_midi_pedal_cc_action('comp_thresh', -40.0, 0.0)),
    dict(id='comp_makeup',   label='Compressor Makeup Gain', category='Pedals', kind='cc',
         action=_midi_pedal_cc_action('comp_makeup', 0.0, 24.0)),

    dict(id='pedal_wah_on',    label='Wah Enabled', category='Pedals', kind='toggle',
         action=_midi_toggle_action('wah_var', lambda app, v: setattr(app.amp.pedals, 'wah_on', v))),
    dict(id='wah_pos',       label='Wah Position', category='Pedals', kind='cc',
         action=_midi_wah_pos_action()),
    # A single CC/knob is a fine way to set Wah Position directly, but a
    # momentary pad can't represent an absolute 0-127 sweep at all — a
    # pad hit is a discrete event, not a continuous value. These two
    # trigger targets are the pad-friendly alternative: press one to
    # step the position up, the other down, reusing the exact same
    # step-size logic (and Settings-tab step-size control) as the
    # existing keyboard Wah nudge.
    dict(id='wah_pos_up',    label='Wah Position Up (pad)', category='Pedals', kind='trigger',
         action=_midi_trigger_action(lambda app: app._nudge_cc_target('wah_pos', 1))),
    dict(id='wah_pos_down',  label='Wah Position Down (pad)', category='Pedals', kind='trigger',
         action=_midi_trigger_action(lambda app: app._nudge_cc_target('wah_pos', -1))),

    dict(id='pedal_fuzz_on',   label='Fuzz Enabled', category='Pedals', kind='toggle',
         action=_midi_toggle_action('fuzz_var', lambda app, v: setattr(app.amp.pedals, 'fuzz_on', v))),
    dict(id='fuzz_drive',    label='Fuzz Drive', category='Pedals', kind='cc',
         action=_midi_pedal_cc_action('fuzz_drive', 1.0, 10.0)),

    dict(id='pedal_dist_on',   label='Distortion Enabled', category='Pedals', kind='toggle',
         action=_midi_toggle_action('dist_var', lambda app, v: setattr(app.amp.pedals, 'dist_on', v))),
    dict(id='dist_drive',    label='Distortion Drive', category='Pedals', kind='cc',
         action=_midi_pedal_cc_action('dist_drive', 1.0, 10.0)),

    dict(id='pedal_od_on',     label='Overdrive Enabled', category='Pedals', kind='toggle',
         action=_midi_toggle_action('od_var', lambda app, v: setattr(app.amp.pedals, 'od_on', v))),
    dict(id='od_drive',      label='Overdrive Drive', category='Pedals', kind='cc',
         action=_midi_pedal_cc_action('od_drive', 1.0, 10.0)),

    dict(id='pedal_pitch_on', label='Pitch Shifter Enabled', category='Pedals', kind='toggle',
         action=_midi_toggle_action('pitch_var', lambda app, v: setattr(app.amp.pedals, 'pitch_on', v))),
    dict(id='pitch_mix',     label='Pitch Shifter Mix', category='Pedals', kind='cc',
         action=_midi_pedal_cc_action('pitch_mix', 0.0, 1.0)),
    dict(id='pedal_phaser_on', label='Phaser Enabled', category='Pedals', kind='toggle',
         action=_midi_toggle_action('phaser_var', lambda app, v: setattr(app.amp.pedals, 'phaser_on', v))),
    dict(id='phaser_rate',   label='Phaser Rate', category='Pedals', kind='cc',
         action=_midi_pedal_cc_action('phaser_rate', 0.05, 5.0)),
    dict(id='phaser_depth',  label='Phaser Depth', category='Pedals', kind='cc',
         action=_midi_pedal_cc_action('phaser_depth', 0.0, 1.0)),

    dict(id='pedal_chorus_on', label='Chorus/Flanger/Vibrato/Doubler Enabled', category='Pedals', kind='toggle',
         action=_midi_toggle_action('ch_var', lambda app, v: setattr(app.amp.pedals, 'chorus_on', v))),
    dict(id='chorus_rate',   label='Chorus Rate', category='Pedals', kind='cc',
         action=_midi_pedal_cc_action('chorus_rate', 0.1, 5.0)),
    dict(id='chorus_mix',    label='Chorus Mix', category='Pedals', kind='cc',
         action=_midi_pedal_cc_action('chorus_mix', 0.0, 1.0)),

    dict(id='pedal_tremolo_on', label='Tremolo Enabled', category='Pedals', kind='toggle',
         action=_midi_toggle_action('trem_var', lambda app, v: setattr(app.amp.pedals, 'tremolo_on', v))),
    dict(id='tremolo_rate',  label='Tremolo Rate', category='Pedals', kind='cc',
         action=_midi_pedal_cc_action('tremolo_rate', 0.5, 15.0)),
    dict(id='tremolo_depth', label='Tremolo Depth', category='Pedals', kind='cc',
         action=_midi_pedal_cc_action('tremolo_depth', 0.0, 1.0)),

    dict(id='pedal_rotary_on', label='Rotary Enabled', category='Pedals', kind='toggle',
         action=_midi_toggle_action('rot_var', lambda app, v: setattr(app.amp.pedals, 'rotary_on', v))),
    dict(id='rotary_depth',  label='Rotary Depth', category='Pedals', kind='cc',
         action=_midi_pedal_cc_action('rotary_depth', 0.0, 1.0)),
    dict(id='rotary_speed',  label='Rotary Speed (Slow / Fast)', category='Pedals', kind='trigger',
         action=_midi_trigger_action(lambda app: app._rotary_toggle_speed())),

    dict(id='pedal_delay_on',  label='Delay Enabled', category='Pedals', kind='toggle',
         action=_midi_toggle_action('dly_var', lambda app, v: setattr(app.amp.pedals, 'delay_on', v))),
    dict(id='delay_time',    label='Delay Time', category='Pedals', kind='cc',
         action=_midi_delay_time_action()),
    dict(id='delay_mix',     label='Delay Mix', category='Pedals', kind='cc',
         action=_midi_pedal_cc_action('delay_mix', 0.0, 1.0)),

    dict(id='pedal_reverb_on', label='Reverb Enabled', category='Pedals', kind='toggle',
         action=_midi_toggle_action('rev_var', lambda app, v: setattr(app.amp.pedals, 'reverb_on', v))),
    dict(id='reverb_size',   label='Reverb Size', category='Pedals', kind='cc',
         action=_midi_pedal_cc_action('reverb_size', 0.1, 1.0)),
    dict(id='reverb_mix',    label='Reverb Mix', category='Pedals', kind='cc',
         action=_midi_pedal_cc_action('reverb_mix', 0.0, 1.0)),
    dict(id='reverb_shimmer', label='Reverb Shimmer', category='Pedals', kind='cc',
         action=_midi_pedal_cc_action('reverb_shimmer', 0.0, 1.0)),
    dict(id='reverb_decay',  label='Reverb Decay', category='Pedals', kind='cc',
         action=_midi_pedal_cc_action('reverb_decay', 0.0, 1.0)),

    # Tuner Mute is a global kill switch ahead of the reorderable chain,
    # not part of it (same distinction PedalChain itself makes) — listed
    # last among the pedal targets rather than implying it has a chain
    # position.
    dict(id='pedal_mute',      label='Tuner Mute', category='Pedals', kind='toggle',
         action=_midi_toggle_action('mute_var', lambda app, v: setattr(app.amp.pedals, 'mute', v))),

    # ── EQ / Amp / Levels ──────────────────────────────────────
    dict(id='eq_on', label='EQ Enabled', category='EQ / Amp', kind='toggle',
         action=_midi_toggle_amp_attr_action('eq_on_var', 'eq_on')),
    dict(id='eq_band_0', label='EQ 100 Hz', category='EQ / Amp', kind='cc', action=_midi_eq_band_action(0)),
    dict(id='eq_band_1', label='EQ 400 Hz', category='EQ / Amp', kind='cc', action=_midi_eq_band_action(1)),
    dict(id='eq_band_2', label='EQ 1 kHz',  category='EQ / Amp', kind='cc', action=_midi_eq_band_action(2)),
    dict(id='eq_band_3', label='EQ 2.5 kHz',category='EQ / Amp', kind='cc', action=_midi_eq_band_action(3)),
    dict(id='eq_band_4', label='EQ 6 kHz',  category='EQ / Amp', kind='cc', action=_midi_eq_band_action(4)),
    dict(id='eq_level',  label='EQ Level',  category='EQ / Amp', kind='cc', action=_midi_eq_level_action()),
    dict(id='in_gain',   label='Input Gain',  category='EQ / Amp', kind='cc',
         action=_midi_gain_action('in_gain', -12.0, 24.0, 'in_gain_sl', 'in_gain_val')),
    dict(id='out_gain',  label='Output Gain', category='EQ / Amp', kind='cc',
         action=_midi_gain_action('out_gain', *OUT_GAIN_RANGE_DB, 'out_gain_sl', 'out_gain_val')),
    dict(id='master_gain', label='Master Volume', category='EQ / Amp', kind='cc',
         action=_midi_gain_action('master_gain', *MASTER_RANGE_DB, 'master_sl', 'master_val')),
    dict(id='gate_thr',  label='Noise Gate Threshold', category='EQ / Amp', kind='cc',
         action=_midi_gate_action()),
    dict(id='hum_on', label='Hum Filter Enabled', category='EQ / Amp', kind='toggle',
         action=_midi_toggle_amp_attr_action('hum_var', 'on', 'hum')),

    # ── Transport / Looper / Tuner (pad triggers) ─────────────
    dict(id='panic_mute_all', label='Panic (Mute All)', category='Transport', kind='toggle',
         action=_midi_toggle_action('panic_var', lambda app, v: app._set_panic(v))),
    dict(id='rec_toggle', label='Record Start/Stop', category='Transport', kind='toggle',
         action=_midi_toggle_action('rec_var', lambda app, v: app._rec_set(v))),
    dict(id='tap_tempo',   label='Tap Tempo', category='Transport', kind='trigger',
         action=_midi_trigger_action(lambda app: app._tap())),
    dict(id='metro_toggle',label='Metronome Start/Stop', category='Transport', kind='trigger',
         action=_midi_trigger_action(lambda app: app._toggle_metro())),
    dict(id='amp_toggle',  label='Amp Start/Stop', category='Transport', kind='trigger',
         action=_midi_trigger_action(lambda app: app._toggle_amp())),
    dict(id='tuner_toggle',label='Tuner Start/Stop', category='Transport', kind='trigger',
         action=_midi_trigger_action(lambda app: app._toggle_tuner())),
    dict(id='loop_rec',    label='Loop Record / Arm', category='Transport', kind='trigger',
         action=_midi_trigger_action(lambda app: app._loop_rec())),
    dict(id='loop_stop',   label='Loop Stop Recording', category='Transport', kind='trigger',
         action=_midi_trigger_action(lambda app: app.looper.stop_record())),
    dict(id='ir_ab_toggle',label='Cabinet IR A/B Toggle', category='Transport', kind='trigger',
         action=_midi_trigger_action(lambda app: app._toggle_ab())),
    dict(id='ir_blend_toggle', label='Cabinet IR Blend Enabled', category='Transport', kind='toggle',
         action=_midi_toggle_action('ir_blend_on_var', lambda app, v: app._toggle_ir_blend())),
    dict(id='ir_blend_amount', label='Cabinet IR Blend Amount', category='Transport', kind='cc',
         action=_midi_ir_blend_action()),
]
# Scenes: four variations of the loaded profile (see App._scene_select). Filed under Transport like the other pad triggers.
SCENE_COUNT = 4
SCENE_LETTERS = 'ABCD'
MIDI_MAPPABLE_TARGETS += [
    dict(id=f'scene_{SCENE_LETTERS[i].lower()}', label=f'Scene {SCENE_LETTERS[i]}', category='Transport', kind='trigger',
         action=_midi_trigger_action(lambda app, i=i: app._scene_select(i)))
    for i in range(SCENE_COUNT)
] + [
    dict(id='scene_next', label='Next Scene', category='Transport', kind='trigger',
         action=_midi_trigger_action(lambda app: app._scene_step(1))),
    dict(id='scene_prev', label='Previous Scene', category='Transport', kind='trigger',
         action=_midi_trigger_action(lambda app: app._scene_step(-1))),
]
MIDI_TARGETS_BY_ID = {t['id']: t for t in MIDI_MAPPABLE_TARGETS}

def _build_keybind_targets():
    """The Keybinds section (Settings tab) maps the same functions as the
    MIDI Controller section, in the same order — one registry, two UIs —
    so they can't drift apart the way two hand-maintained lists could.
    The one real difference: a keyboard key is a discrete press, not a
    knob's continuous 0-127 sweep, so each 'cc' (continuous) target
    becomes a pad-style Up/Down nudge pair instead, the same idea the
    Wah Position Up/Down MIDI pad targets already use — generalized here
    to every knob via App._nudge_cc_target() rather than one hand-written
    pair per knob. Wah Position itself is skipped in that generalization
    since it already has its own hand-written pair above, reused as-is."""
    out = []
    for t in MIDI_MAPPABLE_TARGETS:
        if t['kind'] != 'cc':
            out.append(t)
            continue
        if f"{t['id']}_up" in MIDI_TARGETS_BY_ID:
            continue   # already has a hand-written pair (e.g. wah_pos) — falls through when reached below
        for suffix, word, direction in ((' Up', 'up', 1), (' Down', 'down', -1)):
            out.append(dict(
                id=f"{t['id']}_kb_{word}", label=t['label'] + suffix, category=t['category'],
                kind='trigger',
                action=_midi_trigger_action(lambda app, tid=t['id'], d=direction: app._nudge_cc_target(tid, d))))
    return out

KEYBIND_MAPPABLE_TARGETS = _build_keybind_targets()
KEYBIND_TARGETS_BY_ID = {t['id']: t for t in KEYBIND_MAPPABLE_TARGETS}

# ─────────────────────────────────────────────────────────────
# LPD8 mk2 pad LED feedback — unofficial. Akai's own tech support says
# there's no documented way to drive this device's pad LEDs from
# incoming MIDI (unlike the original LPD8, which does support it via
# plain Note On messages) — this SysEx sequence is reverse-engineered by
# a third party (github.com/john-kuan/lpd8mk2sysex), not from an Akai
# spec, so treat it as "known to work as of one tester's unit", not a
# guarantee. Everything here is wrapped defensively: worst case if it's
# wrong is the pads just don't light, never a crash or a hang.
# ─────────────────────────────────────────────────────────────

LPD8_MK2_MFR_ID  = 0x47   # Akai Professional
LPD8_MK2_PRODUCT = 0x4C   # LPD8 mk2

# Factory-default Note-mode note numbers for pads 1-8 (channel 1). This
# is the only way to know which physical pad a given incoming note
# belongs to without a pad-index configuration UI of our own — if the
# pads have been remapped to different notes in Akai's Editor, LED
# feedback for that pad simply won't find a match and stays off.
LPD8_MK2_PAD_NOTES = [36, 37, 38, 39, 40, 41, 42, 43]

def _lpd8_pad_index_for_note(note):
    try:
        return LPD8_MK2_PAD_NOTES.index(note)
    except ValueError:
        return None

def _hex_to_rgb(hex_color):
    h = hex_color.lstrip('#')
    return tuple(int(h[i:i+2], 16) for i in (0, 2, 4))

def _midi_port_base_name(name):
    """Strips a trailing ' <digits>' index rtmidi appends per-direction —
    a single physical device (confirmed against a real LPD8 mk2) can
    enumerate as 'LPD8 mk2 0' on input and 'LPD8 mk2 1' on output, same
    device, different trailing index. Used to match an input port to its
    corresponding output port when their exact names don't line up."""
    return re.sub(r'\s+\d+$', '', name)

def _lpd8_mk2_pad_color_sysex(colors):
    """colors: list of 8 (r,g,b) tuples, each channel 0-255 (the same
    range every other color constant in this file uses) — scaled here to
    the pad protocol's 0-127-per-channel range. Returns the full 8-pad
    'Pad LED Color Update' SysEx message; there's no documented way to
    address a single pad, so every refresh resends all 8."""
    body = bytearray([0xF0, LPD8_MK2_MFR_ID, 0x7F, LPD8_MK2_PRODUCT, 0x06, 0x00, 0x30])
    for r, g, b in colors:
        for c in (r, g, b):
            v = (int(c) * 127) // 255
            body += bytes([0x00, v & 0x7F])
    body.append(0xF7)
    return bytes(body)


class MidiController:
    """Reads MIDI input on its own thread (rtmidi's callback) and queues
    raw (kind, number, value) events for the GUI thread to drain and
    dispatch — Tkinter widgets aren't safe to touch from a non-GUI
    thread, so nothing here calls into the App directly. Nothing in this
    class is Akai-specific; it just decodes standard MIDI Note On/Off
    and Control Change messages, the same for any class-compliant
    controller."""
    def __init__(self, event_q):
        self.event_q = event_q
        self.midi_in = None
        self.midi_out = None   # optional — pad LED feedback (e.g. LPD8 mk2 SysEx) only
        self.port_name = None

    # A single, reused rtmidi.MidiIn() for port enumeration — constructing
    # and immediately discarding a fresh one on every list_ports() call
    # (the Settings tab rebuilds its device dropdown fairly often) is a
    # known trigger for a macOS CoreMIDI crash: thestk/rtmidi#262 and
    # related reports tie it to churning through MidiIn/CoreMIDI client
    # objects, surfaced here as a genuine CI failure — this exact crash
    # (a fatal, uncatchable "PyEval_RestoreThread... GIL" abort, not a
    # normal Python exception) on a GitHub Actions macos-latest runner
    # the first time list_ports() ran inside a real App build. Reusing
    # one instance for the process's lifetime avoids the repeated
    # client-churn entirely.
    _probe_midi_in = None

    @staticmethod
    def list_ports():
        if not HAS_MIDI: return []
        try:
            if MidiController._probe_midi_in is None:
                MidiController._probe_midi_in = rtmidi.MidiIn()
            return list(MidiController._probe_midi_in.get_ports())
        except Exception:
            return []

    def open(self, port_name):
        self.close()
        if not HAS_MIDI: return False
        try:
            midi_in = rtmidi.MidiIn()
            ports = midi_in.get_ports()
            if port_name not in ports:
                return False
            midi_in.open_port(ports.index(port_name))
            midi_in.ignore_types(sysex=True, timing=True, active_sense=True)
            midi_in.set_callback(self._on_message)
            self.midi_in = midi_in
            self.port_name = port_name
        except Exception:
            return False
        self._open_output(port_name)
        return True

    def _open_output(self, port_name):
        """Best-effort open of the matching output port (see below)."""
        # Output port for pad LED feedback — best-effort and entirely
        # optional. Most controllers are input-only as far as this app
        # is concerned, so a missing/failed output port never blocks the
        # input connection above. Matched by base name, not exact name:
        # confirmed directly against a real LPD8 mk2 that rtmidi enumerates
        # its single physical device as "LPD8 mk2 0" (input) and
        # "LPD8 mk2 1" (output) — an exact-string match would silently
        # never find the output port on this hardware at all.
        try:
            midi_out = rtmidi.MidiOut()
            out_ports = midi_out.get_ports()
            out_port_name = port_name if port_name in out_ports else None
            if out_port_name is None:
                base = _midi_port_base_name(port_name)
                out_port_name = next((p for p in out_ports
                                       if _midi_port_base_name(p) == base), None)
            if out_port_name is not None:
                midi_out.open_port(out_ports.index(out_port_name))
                self.midi_out = midi_out
        except Exception:
            self.midi_out = None
        return self.midi_out is not None

    def reopen_output(self):
        """Drop and re-open the output port. A stale handle (device
        re-plugged, driver hiccup) makes every later SysEx silently go
        nowhere, which looked like the LPD8 LEDs being 'spotty'."""
        if not HAS_MIDI or not self.port_name:
            return False
        if self.midi_out is not None:
            try: self.midi_out.close_port()
            except Exception: pass
            self.midi_out = None
        return self._open_output(self.port_name)

    def close(self):
        if self.midi_in is not None:
            try: self.midi_in.close_port()
            except Exception: pass
            self.midi_in = None
            self.port_name = None
        if self.midi_out is not None:
            try: self.midi_out.close_port()
            except Exception: pass
            self.midi_out = None

    def send_sysex(self, data):
        """Best-effort SysEx send. Returns False (never raises) if there's
        no open output port, or the device rejects/ignores the message —
        the only consequence of either is the pad LEDs staying dark."""
        if self.midi_out is None:
            return False
        try:
            self.midi_out.send_message(list(data))
            return True
        except Exception:
            return False

    def _on_message(self, event, _data=None):
        message, _deltatime = event
        if len(message) < 2:
            return
        status = message[0] & 0xF0
        try:
            if status == 0xB0 and len(message) >= 3:
                self.event_q.put_nowait(('cc', message[1], message[2]))
            elif status == 0x90 and len(message) >= 3:
                kind = 'note_on' if message[2] > 0 else 'note_off'
                self.event_q.put_nowait((kind, message[1], message[2]))
            elif status == 0x80:
                self.event_q.put_nowait(('note_off', message[1], 0))
        except queue.Full:
            pass


# ─────────────────────────────────────────────────────────────
# Pedal chain — pre-NAM effects
# ─────────────────────────────────────────────────────────────

# _SVF, _soft_clip, _asymmetric_clip, DCBlocker, _hard_clip, Oversampler,
# _muff_tone, and DEFAULT_PEDAL_ORDER all moved to pedals.py along with
# PedalChain itself (see the import near the top of this file) — they
# were PedalChain's own internal implementation details and nothing
# outside this block ever referenced them directly.

# Section title shown on the Pedals tab for each pedal — single source of
# truth shared by the _sec() calls that build each section and by
# App.__init__'s accordion-state normalization (see PEDALS_ACCORDION_GROUP
# below), so the two can't drift the way two copies of the same title
# string could.
PEDAL_SECTION_TITLES = {
    'comp':   'Compressor (tube-style)',
    'wah':    'Wah',
    'fuzz':   'Fuzz',
    'dist':   'Distortion',
    'od':     'Overdrive / Boost',
    'pitch':  'Pitch Shifter',
    'phaser': 'Phaser',
    'chorus': 'Chorus / Flanger / Vibrato / Doubler',
    'tremolo': 'Tremolo',
    'rotary': 'Rotary Speaker',
    'delay':  'Delay',
    'reverb': 'Reverb',
}
# The Pedals tab's effect sections behave as an accordion (see _sec()'s
# `group` param) — opening one collapses whichever of the others was
# open, so at most one is ever expanded at a time. Compressor starts
# open, the rest start closed.
PEDALS_ACCORDION_GROUP = 'pedals'
DEFAULT_OPEN_PEDAL_SECTION = PEDAL_SECTION_TITLES['comp']

# The I/O & Levels tab's sections behave the same way — Audio Devices
# starts open (the thing you most often need right after launch), the
# rest start closed. The Start Amp button lives outside this accordion
# entirely (see App._tab_io) so it's always visible regardless of which
# section is open or how far the tab is scrolled.
IO_ACCORDION_GROUP = 'io'
IO_SECTION_TITLES = ['Audio Devices', 'Levels', 'Noise Gate', 'Hum Filter']
DEFAULT_OPEN_IO_SECTION = 'Audio Devices'

# Pedal Status strip (Pedals tab) — one small stompbox-style icon per
# pedal, each keyed the same way DEFAULT_PEDAL_ORDER/PedalChain.order
# are: (short label baked into the icon, body color). Purely cosmetic —
# see _build_pedal_icon_image()/App._build_pedal_status_strip().
PEDAL_ICON_SPECS = {
    'comp':   ('COMP', '#3d6b84'),
    'wah':    ('WAH',  '#8a3d84'),
    'fuzz':   ('FUZZ', '#c1611f'),
    'dist':   ('DIST', '#a83c3c'),
    'od':     ('OD',   '#c99a2e'),
    'pitch':  ('PITCH', '#2f8f83'),
    'phaser': ('PHAS', '#b0507a'),
    'chorus': ('CHOR', '#3d84a8'),
    'tremolo': ('TREM', '#4f7f9a'),
    'rotary': ('ROT',  '#9a6a3d'),
    'delay':  ('DLY',  '#3d8a5c'),
    'reverb': ('REV',  '#6a5a9c'),
}
# What the Pedal Board shows under each pedal's name: the pedal's group, and
# the one setting that tells you what it is currently set to be (its type,
# or its main knob for pedals with no type). PEDAL_BOARD_SUMMARY returns the
# short text from the live PedalChain.
PEDAL_BOARD_NAMES = {
    'comp': 'Compressor', 'wah': 'Wah', 'fuzz': 'Fuzz', 'dist': 'Distortion', 'od': 'Overdrive',
    'pitch': 'Pitch', 'phaser': 'Phaser', 'chorus': 'Chorus', 'tremolo': 'Tremolo', 'rotary': 'Rotary',
    'delay': 'Delay', 'reverb': 'Reverb',
}
PEDAL_GROUPS = [
    ('Dynamics & filter', ('comp', 'wah')),
    ('Drive',             ('fuzz', 'dist', 'od')),
    ('Modulation',        ('pitch', 'phaser', 'chorus', 'tremolo', 'rotary')),
    ('Time',              ('delay', 'reverb')),
]
_PEDAL_TYPE_NAMES = {
    'wah_mode': {'manual': 'Manual', 'auto': 'Auto', 'envelope': 'Envelope'},
    'fuzz_mode': {'fuzz_face': 'Fuzz Face', 'tone_bender': 'Tone Bender', 'big_muff': 'Big Muff'},
    'dist_mode': {'ds1': 'DS-1', 'rat': 'RAT', 'dist_plus': 'Dist+', 'metal': 'Metal'},
    'od_mode': {'tubescreamer': 'Tubescreamer', 'klon': 'Klon', 'bd2': 'Blues Driver', 'boost': 'Boost'},
    'chorus_mode': {'chorus': 'Chorus', 'flanger': 'Flanger', 'vibrato': 'Vibrato', 'doubler': 'Doubler'},
    'delay_mode': {'tape': 'Tape', 'digital': 'Digital'},
    'rotary_speed': {'slow': 'Slow', 'fast': 'Fast', 'brake': 'Brake'},
    'reverb_type': {'room': 'Room', 'plate': 'Plate', 'spring': 'Spring', 'cloud': 'Cloud', 'shimmer': 'Shimmer'},
}

def PEDAL_BOARD_SUMMARY(code, p):
    """Short text for a pedal's Board tile: its current type, or its main setting."""
    def t(attr):
        return _PEDAL_TYPE_NAMES[attr].get(getattr(p, attr), str(getattr(p, attr)))
    if code == 'comp':    return f'{p.comp_ratio:.0f}:1'
    if code == 'wah':     return t('wah_mode')
    if code == 'fuzz':    return t('fuzz_mode')
    if code == 'dist':    return t('dist_mode')
    if code == 'od':      return t('od_mode')
    if code == 'pitch':   return f'{int(p.pitch_semi):+d} st' + (f' / {int(p.pitch_semi2):+d}' if p.pitch_level2 > 0 else '')
    if code == 'phaser':  return f'{p.phaser_rate:.1f} Hz'
    if code == 'chorus':  return t('chorus_mode')
    if code == 'tremolo': return f'{p.tremolo_rate:.1f} Hz'
    if code == 'rotary':  return t('rotary_speed')
    if code == 'delay':   return f'{t("delay_mode")} {p._delay_time_secs() * 1000:.0f} ms'
    if code == 'reverb':  return t('reverb_type')
    return ''

# The three fixed blocks of the Rig: not pedals (no on/off, no drag), but each opens its own page in the inspector.
RIG_TILES = {
    'input':  ('Input',  'Audio input, input gain, noise gate, hum filter'),
    'amp':    ('Amp',    'NAM model, cabinet IRs, EQ'),
    'eq':     ('EQ',     '5-band graphic EQ, after the amp and cab'),
    'output': ('Output', 'Audio output, levels, master volume'),
}

PEDAL_ICON_SIZE = (56, 72)   # px
_PEDAL_ICON_PHOTO_CACHE = {}   # code -> ImageTk.PhotoImage, built once and reused

def _build_pedal_icon_image(label, fill, size=PEDAL_ICON_SIZE):
    """A small stompbox-style icon: a rounded-rect body (reusing the same
    helper the rounded-button skin uses), a knob, and the pedal's short
    label baked in. Static per pedal type — the live on/off state is a
    separate Canvas oval ("LED") drawn on top of this in the Pedals tab,
    so toggling a pedal only needs to recolor that oval, not regenerate
    the icon bitmap."""
    w, h = size
    img = _rounded_rect_image(size, 10, fill, outline='#000000', outline_width=1)
    d = ImageDraw.Draw(img)
    kr = 9
    kx, ky = w // 2, 26
    d.ellipse([kx - kr, ky - kr, kx + kr, ky + kr],
              fill='#00000040', outline='#ffffff70', width=1)
    d.line([kx, ky - kr + 3, kx, ky], fill='#ffffffb0', width=2)
    try:
        font = ImageFont.load_default(size=12)
    except TypeError:
        font = ImageFont.load_default()   # older Pillow without a size= param
    tb = d.textbbox((0, 0), label, font=font)
    tw, th = tb[2] - tb[0], tb[3] - tb[1]
    d.text(((w - tw) / 2 - tb[0], h - th - 12 - tb[1]), label, fill='#f2f2f2', font=font)
    return img

def _dim_icon_image(img):
    """The icon for a switched-off pedal: washed out and darker, corners still transparent."""
    r, g, b, a = img.convert('RGBA').split()
    rgb = Image.merge('RGB', (r, g, b))
    rgb = Image.blend(rgb, rgb.convert('L').convert('RGB'), 0.7).point(lambda v: int(v * 0.6))
    return Image.merge('RGBA', (*rgb.split(), a))

def _get_pedal_icon_photo(code, dim=False):
    key = (code, dim)
    photo = _PEDAL_ICON_PHOTO_CACHE.get(key)
    if photo is None and HAS_PIL:
        label, fill = PEDAL_ICON_SPECS[code]
        img = _build_pedal_icon_image(label, fill)
        photo = ImageTk.PhotoImage(_dim_icon_image(img) if dim else img)
        _PEDAL_ICON_PHOTO_CACHE[key] = photo
        _UI_IMAGE_REFS.append(photo)
    return photo

_SMALL_ICON_CACHE = {}

def _get_small_pedal_icon(code, dim=False, size=(24, 31)):
    """The pedal's board icon scaled down, for the Library's scene overview (lit = on in that scene, washed out = off)."""
    key = (code, dim, size)
    ph = _SMALL_ICON_CACHE.get(key)
    if ph is None and HAS_PIL:
        label, fill = PEDAL_ICON_SPECS[code]
        img = _build_pedal_icon_image(label, fill)
        if dim:
            img = _dim_icon_image(img)
        ph = ImageTk.PhotoImage(img.resize(size, Image.LANCZOS))
        _SMALL_ICON_CACHE[key] = ph
        _UI_IMAGE_REFS.append(ph)
    return ph


class _FlowFrame(tk.Frame):
    """Children flow left to right and wrap to the width, like words in a paragraph (a pedal's control cards)."""
    def __init__(self, parent, bg, gap=6):
        super().__init__(parent, bg=bg)
        self._items, self._hidden, self._gap, self._key = [], set(), gap, None
        self.bind('<Configure>', lambda e: self.reflow())

    def add(self, w):
        self._items.append(w)
        self._key = None
        self.after_idle(self.reflow)
        return w

    def set_visible(self, w, visible):
        w = getattr(w, 'outer', w)
        (self._hidden.discard if visible else self._hidden.add)(w)
        self._key = None
        self.reflow()

    _MAX_CARD_W = 460

    def reflow(self):
        """Lay the cards out in as many equal columns as fit, then let each card take its column's full width (up to
        a cap), so the controls use the panel's width instead of sitting in a fixed-size clump."""
        try:
            width = max(1, self.winfo_width() - 4)
            items = [w for w in self._items if w not in self._hidden and w.winfo_exists()]
            for w in self._items:
                if w in self._hidden:
                    w.grid_forget()
            if not items:
                return
            need = max(w.winfo_reqwidth() for w in items)
            cols = max(1, min(len(items), (width + self._gap) // (need + self._gap)))
            card_w = int(min(self._MAX_CARD_W, max(need, (width - self._gap * (cols - 1)) // cols)))
            key = (cols, card_w, tuple(id(w) for w in items))
            if key == self._key:
                return
            self._key = key
            for w in items:
                w.grid_forget()
            for c in range(self.grid_size()[0] + 1):
                self.columnconfigure(c, minsize=0, weight=0)
            for c in range(cols):
                self.columnconfigure(c, minsize=card_w, weight=0)
            for i, w in enumerate(items):
                w.grid(row=i // cols, column=i % cols, padx=(0, self._gap), pady=(0, self._gap), sticky='new')
        except tk.TclError:
            pass


# PedalChain itself now lives in pedals.py (imported near the top of
# this file) — split out alongside its helper functions/classes above.

# ─────────────────────────────────────────────────────────────
# Tone player (pitch pipe)
# ─────────────────────────────────────────────────────────────

class TonePlayer:
    def play(self, freq):
        if sd is None: return
        sd.stop()
        t    = np.linspace(0, 1.0, SAMPLE_RATE, endpoint=False)
        wave = 0.25 * np.sin(2*np.pi*freq*t)
        f    = 2000
        env  = np.ones(len(wave)); env[:f] = np.linspace(0,1,f); env[-f:] = np.linspace(1,0,f)
        sd.play((wave*env).astype(np.float32), SAMPLE_RATE, loop=True)
    def stop(self):
        if sd is not None: sd.stop()

# ─────────────────────────────────────────────────────────────
# Process priority — real-time audio needs the OS scheduler on its side
# ─────────────────────────────────────────────────────────────

def _set_process_priority(high):
    """Ask Windows to schedule this process more favorably while the amp
    is running. Even comfortable average headroom doesn't help if the OS
    hands most CPU time to whatever else has focus (a browser, etc.) —
    that's exactly the kind of contention that causes an occasional missed
    callback deadline, heard as a click or a burst of crackle. HIGH_PRIORITY
    (not REALTIME_PRIORITY, which can wedge the whole system if something
    in this process misbehaves) is the standard, safe middle ground real
    audio apps use. Best-effort: silently does nothing on non-Windows
    platforms, or if it fails for any reason."""
    try:
        import ctypes
        HIGH_PRIORITY_CLASS   = 0x00000080
        NORMAL_PRIORITY_CLASS = 0x00000020
        k32 = ctypes.windll.kernel32
        # Default ctypes return-type guessing (32-bit signed int) mangles
        # GetCurrentProcess()'s pseudo-handle on 64-bit Python — it comes
        # back as 0, and every call using it then silently fails. Explicit
        # types are required for this to actually work.
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        handle = k32.GetCurrentProcess()
        k32.SetPriorityClass(
            handle, HIGH_PRIORITY_CLASS if high else NORMAL_PRIORITY_CLASS)
    except Exception:
        pass

# ─────────────────────────────────────────────────────────────
# Amp processor (live duplex stream)
# ─────────────────────────────────────────────────────────────

class AmpProcessor:
    def __init__(self):
        self.lock       = threading.Lock()
        self.stream     = None
        self.running    = False
        self.in_dev     = None
        self.out_dev    = None
        self.in_gain    = 1.0
        self.out_gain   = 1.0
        self.master_gain = 1.0      # global master volume — never saved in profiles
        self.recorder   = None      # Recorder | None — set by App while a take is running
        self.peak_hold  = 0.0       # loudest output sample since the GUI last read it (pre-master)
        self.gate_thr   = 0.01      # noise gate threshold (linear)
        self.gate_open  = False
        self.gate_att   = 0.0
        self.gate_mode    = 'standard'   # 'standard' | 'smart' (see SmartGate)
        self.gate_range   = SMART_GATE_RANGE_DB
        self.gate_release = SMART_GATE_RELEASE_MS
        self.gate_hold    = SMART_GATE_HOLD_MS
        self.gate_hush    = SMART_GATE_HUSH
        self._smart_gate  = SmartGate(SAMPLE_RATE)
        self.nam        = None      # StreamingNAM | None
        self.nam_on     = False
        self.ir_slots   = [IRConv() for _ in range(MAX_IR_SLOTS)]
        self.ir_loaded  = [False] * MAX_IR_SLOTS
        self.ir_active  = -1        # -1 = bypass
        # IR blending — an extension of the existing A/B slots (ir_ab_a/
        # ir_ab_b on the App side), not a separate pair: when enabled,
        # BOTH of those slots run their own convolution every block
        # (each IRConv keeps its own overlap-add tail, so running two at
        # once is safe) and get mixed at ir_blend (0.0 = all A, 1.0 = all
        # B) instead of only whichever single slot ir_active points at.
        self.ir_blend_on = False
        self.ir_blend    = 0.5
        self.ir_blend_a  = -1
        self.ir_blend_b  = -1
        self.eq         = BiquadState(SAMPLE_RATE)
        self.eq_on      = True
        self.xruns      = 0
        # Global "panic" kill switch — unlike pedals.mute (silences only
        # the live input ahead of the chain), this zeroes the FINAL mixed
        # output in _cb(), after pedals/NAM/IR/EQ/looper/metronome have
        # all already run — so it can't miss a sound source no matter
        # where in the chain it's added later, and everything underneath
        # (looper recording/playback position, metronome scheduling)
        # keeps advancing normally and resumes exactly in sync once
        # un-panicked. Deliberately not saved/restored with the session —
        # reopening the app already-silenced with no visible reason would
        # be its own kind of confusing.
        self.panic      = False
        self.looper     = None   # set by App.__init__
        self.tuner      = None   # set by App.__init__
        self.metro      = None   # set by App.__init__
        self.pedals     = PedalChain(SAMPLE_RATE)
        self.hum        = HumFilter(SAMPLE_RATE)

    def _cb(self, indata, outdata, frames, time_info, status):
        if status.input_underflow or status.output_underflow:
            self.xruns += 1
        raw = indata[:,0].astype(np.float32)
        rec = self.recorder
        dry_tap = raw.copy() if rec is not None else None   # the raw input, before any processing
        raw = self.hum.process(raw)   # mains-hum notch, ahead of everything else
        if self.tuner is not None and self.tuner.shared:
            self.tuner.feed(raw)
        # Pedal chain runs pre-NAM, outside amp.lock (has no shared state)
        bpm = self.metro.bpm if self.metro is not None else 120
        x = self.pedals.process(raw, metro_bpm=bpm)
        with self.lock:
            x = x * self.in_gain
            if self.gate_mode == 'smart':
                x = self._smart_gate.process(x, self.gate_thr, self.gate_range, self.gate_release,
                                             self.gate_hold, self.gate_hush)
            else:
                rms = float(np.sqrt(np.mean(x**2)))
                self.gate_att, ramp = gate_step(self.gate_att, rms >= self.gate_thr, frames)
                x = x * ramp
            if self.nam_on and self.nam is not None:
                try:
                    x = self.nam.process(x)
                    # Safety limiter: some captures have produced runaway
                    # gain (100x+ peak) from this from-scratch inference
                    # engine — left unchecked that reaches the final hard
                    # clip as a shrieking near-square wave, and propagates
                    # into the IR convolution and the looper's recording
                    # too. Only engages when something is clearly wrong
                    # (peak > 1.5); a correctly-calibrated model's normal
                    # output is untouched.
                    peak = float(np.max(np.abs(x))) if x.size else 0.0
                    if peak > 1.5:
                        x = np.tanh(x / peak)
                except: pass
            if (self.ir_blend_on
                    and 0 <= self.ir_blend_a < MAX_IR_SLOTS and self.ir_loaded[self.ir_blend_a]
                    and 0 <= self.ir_blend_b < MAX_IR_SLOTS and self.ir_loaded[self.ir_blend_b]):
                xa = self.ir_slots[self.ir_blend_a].process(x)
                xb = self.ir_slots[self.ir_blend_b].process(x)
                t = self.ir_blend
                x = xa * (1.0 - t) + xb * t
            elif 0 <= self.ir_active < MAX_IR_SLOTS and self.ir_loaded[self.ir_active]:
                x = self.ir_slots[self.ir_active].process(x)
            if self.eq_on:
                x = self.eq.process(x)
        # Post-amp pedals (the ones after the 'amp' marker in the chain order)
        # run on the amp/cab/EQ output, ahead of the looper so a recorded
        # loop still includes them. Like the pre-amp stage they hold no
        # shared state, so they run outside amp.lock.
        x = self.pedals.process_post(x, metro_bpm=bpm)
        with self.lock:
            loop_out = np.zeros(frames, dtype=np.float32)
            if self.looper is not None:
                loop_out = self.looper.process(x)
            # Pull metronome clicks if it is sharing our stream.
            # pull() acquires metro.lock internally, so we must NOT hold
            # amp.lock while calling it — but we're already inside amp.lock
            # here. To avoid the nested-lock deadlock risk we instead store
            # the metro reference and pull outside the lock below.
            mix = (x + loop_out) * self.out_gain
            # What a take records and the meter shows: the processed sound
            # after Output Gain but BEFORE the metronome click and Master
            # Volume, so neither the monitoring level nor the click track
            # ends up in the file.
            wet_tap = None
            if rec is not None:
                wet_tap = mix if rec.include_looper else x * self.out_gain
            pk = float(np.max(np.abs(mix))) if mix.size else 0.0
            if pk > self.peak_hold:
                self.peak_hold = pk
        if rec is not None:
            rec.push(wet_tap, dry_tap)
        # Metro pull happens outside amp.lock to avoid nested-lock deadlock.
        if hasattr(self, 'metro') and self.metro is not None and                 self.metro.running and self.metro.shared:
            metro_chunk = self.metro.pull(frames)
            mix = mix + metro_chunk
        mix = mix * self.master_gain
        np.clip(mix, -1.0, 1.0, out=mix)
        if self.panic:
            # Everything above (pedals, NAM, looper, metronome) already
            # ran and its state already advanced normally — only the
            # actual audible output gets zeroed, so un-panicking picks
            # back up in sync rather than needing anything restarted.
            mix = np.zeros_like(mix)
        outdata[:,0] = mix
        if outdata.shape[1] > 1:
            outdata[:,1] = mix

    def start(self, in_dev=None, out_dev=None, blocksize=256, extra_settings=None):
        if sd is None or self.running: return
        self.in_dev = in_dev; self.out_dev = out_dev
        # Build the stream and start it BEFORE marking ourselves running —
        # if either raises (e.g. PaErrorCode -9997 "Invalid sample rate"),
        # self.running must stay False or the START AMP button gets stuck
        # thinking the amp is already running and just calls stop() on retry.
        stream = sd.Stream(samplerate=SAMPLE_RATE, blocksize=blocksize,
                            device=(in_dev, out_dev),
                            channels=(1, 2), dtype='float32',
                            callback=self._cb, latency='low',
                            extra_settings=extra_settings)
        stream.start()
        self.stream  = stream
        self.running = True
        _set_process_priority(high=True)

    def stop(self):
        self.running = False
        if self.stream:
            try: self.stream.stop(); self.stream.close()
            except: pass
            self.stream = None
        _set_process_priority(high=False)

# ─────────────────────────────────────────────────────────────
# Looper engine
# ─────────────────────────────────────────────────────────────
#
# Architecture
# ────────────
# The Looper lives inside the AmpProcessor audio callback — every block
# the amp processes is also sent to the looper, and the looper's playback
# mix is added back into the output. This keeps everything in a single
# low-latency stream with no extra device opens.
#
# Layers
# ──────
# Up to MAX_LOOP_LAYERS independent layers, each loop_samples long.
# All layers share the same loop length (set before recording starts).
#
# States: IDLE → (arm) → WAITING_FOR_FIRST (countdown beep plays)
#   → RECORDING layer N → PLAYING (layers 0..N-1 loop, N is being recorded)
#   → back to RECORDING next layer OR → DONE (all layers recorded)
#
# Manual mode:  user presses REC to start/stop each layer manually.
# Auto mode:    press START → countdown → records N layers of L seconds
#               automatically, cycling: record → play → record …
#
# The countdown beep and between-layer beep are generated as short sine
# bursts injected directly into the output buffer (no separate stream).

MAX_LOOP_LAYERS = 10

# Looper state constants
_LS_IDLE      = 'idle'
_LS_COUNTDOWN = 'countdown'   # playing a pre-roll beep before first record
_LS_RECORDING = 'recording'
_LS_PLAYING   = 'playing'     # all layers done, looping
_LS_OVERDUB   = 'overdub'     # manual: recording over existing layers


def _beep(freq=880, dur=0.08, sr=SAMPLE_RATE):
    """Short sine burst used for countdown / end-of-loop cue."""
    t = np.linspace(0, dur, int(sr*dur), endpoint=False)
    env = np.minimum(t/0.005, 1.0) * np.minimum((dur-t)/0.005, 1.0)
    return (0.4 * np.sin(2*np.pi*freq*t) * env).astype(np.float32)


class Looper:
    """
    Thread-safe looper engine designed to be driven from inside an audio
    callback.  Call .process(in_block) every callback; it returns the
    playback block to add to the output.
    """
    def __init__(self):
        self.lock          = threading.Lock()
        self.loop_seconds  = 4.0
        self.loop_samples  = int(SAMPLE_RATE * self.loop_seconds)
        self.max_layers    = 3          # how many layers to record
        self.mode          = 'manual'   # 'manual' | 'auto'
        self.layer_vol     = 0.8        # playback mix volume per layer
        self.loop_vol      = 1.0        # master loop output level

        # layer buffers — allocated when loop length is set
        self.layers        = []         # list of np.float32 arrays, all loop_samples long
        self.layer_mute    = []         # list of bool, parallel to self.layers
        self.n_complete    = 0          # how many layers are fully recorded

        # record head for the currently-recording layer
        self._rec_buf      = None       # np.float32[loop_samples]
        self._rec_pos      = 0

        # playback head (same position for all layers — they're all the same length)
        self._play_pos     = 0

        # countdown beep injection
        self._beep_buf     = np.zeros(0, dtype=np.float32)
        self._beep_pos     = 0

        self.state         = _LS_IDLE

        # status string read by the GUI poll loop (no lock needed — Python GIL)
        self.status_text   = 'Idle'
        self.status_color  = DIM

        # auto-mode bookkeeping
        self._auto_layer   = 0         # which layer we're currently on in auto mode
        self._countdown_samples = int(SAMPLE_RATE * 0.5)   # 0.5s beep before first layer
        self._countdown_pos     = 0

        # event queue: looper → GUI (layer complete, all done, etc.)
        self.event_q       = queue.Queue(maxsize=32)

    # ── public API (called from GUI thread) ──────────────────

    def set_loop_length(self, seconds):
        """Call before starting. Re-allocates buffers and resets."""
        with self.lock:
            if self.state != _LS_IDLE:
                return False
            self.loop_seconds = float(seconds)
            self.loop_samples = int(SAMPLE_RATE * seconds)
            self.layers       = []
            self.layer_mute   = []
            self.n_complete   = 0
            self._rec_buf     = None
            self._play_pos    = 0
        return True

    def set_max_layers(self, n):
        with self.lock: self.max_layers = int(n)

    def set_mode(self, mode):
        """'manual' or 'auto' — only effective while idle."""
        with self.lock:
            if self.state == _LS_IDLE: self.mode = mode

    def arm(self):
        """
        Manual mode: start recording the next layer (or start if idle).
        Auto mode: start the automatic sequence.
        In both cases, a short countdown beep plays first.
        Returns False if already running in an incompatible state.
        """
        with self.lock:
            if self.state in (_LS_COUNTDOWN, _LS_RECORDING, _LS_OVERDUB):
                return False
            if self.state == _LS_IDLE or self.state == _LS_PLAYING:
                self._start_countdown()
            return True

    def stop_record(self):
        """Manual mode: finish recording the current layer and move to playback."""
        with self.lock:
            if self.state in (_LS_RECORDING, _LS_OVERDUB):
                self._finish_layer()

    def clear_all(self):
        """Wipe everything and return to IDLE."""
        with self.lock:
            self.layers      = []
            self.layer_mute  = []
            self.n_complete  = 0
            self._rec_buf    = None
            self._rec_pos    = 0
            self._play_pos   = 0
            self.state       = _LS_IDLE
            self.status_text  = 'Idle'
            self.status_color = DIM

    def clear_last(self):
        """Remove the most recently completed layer."""
        with self.lock:
            if not self.layers:
                return
            self.layers.pop()
            if self.layer_mute:
                self.layer_mute.pop()
            self.n_complete = max(0, self.n_complete - 1)
            if not self.layers:
                self.state = _LS_IDLE
                self.status_text  = 'Idle'
                self.status_color = DIM

    def toggle_mute(self, idx):
        """Mute/unmute one recorded layer's playback (recording is unaffected)."""
        with self.lock:
            if 0 <= idx < len(self.layer_mute):
                self.layer_mute[idx] = not self.layer_mute[idx]

    def get_mix(self):
        """Return the full loop as one mixed np.float32[loop_samples] array,
        honoring per-layer mute and the current layer/master volumes —
        i.e. exactly what you currently hear. Used for WAV export."""
        with self.lock:
            if not self.layers:
                return np.zeros(0, dtype=np.float32)
            mix = np.zeros(self.loop_samples, dtype=np.float32)
            for i, layer in enumerate(self.layers):
                if i < len(self.layer_mute) and self.layer_mute[i]:
                    continue
                mix += layer * self.layer_vol
            mix *= self.loop_vol
            np.clip(mix, -1.0, 1.0, out=mix)
            return mix

    def get_layer(self, idx):
        """Return a copy of one layer's raw (unmixed, full-volume) audio."""
        with self.lock:
            if 0 <= idx < len(self.layers):
                return self.layers[idx].copy()
            return None

    # ── internal helpers (must be called with lock held) ─────

    def _start_countdown(self):
        beep = _beep(freq=880, dur=0.08)
        self._beep_buf  = beep
        self._beep_pos  = 0
        self.state = _LS_COUNTDOWN
        self._countdown_pos = int(SAMPLE_RATE * 0.25)  # 0.25s countdown before rec starts
        self.status_text  = 'Ready…'
        self.status_color = '#ffd166'

    def _start_recording(self):
        self._rec_buf  = np.zeros(self.loop_samples, dtype=np.float32)
        self._rec_pos  = 0
        is_first = (self.n_complete == 0)
        self.state = _LS_RECORDING if is_first else _LS_OVERDUB
        n = self.n_complete + 1
        self.status_text  = f'● REC  layer {n}/{self.max_layers}'
        self.status_color = RED
        try: self.event_q.put_nowait(('rec_start', self.n_complete))
        except queue.Full: pass

    def _finish_layer(self):
        """Commit _rec_buf as a new layer and start playing."""
        if self._rec_buf is None:
            return
        # If the recording was cut short (manual stop before loop end), zero-pad
        if self._rec_pos < self.loop_samples:
            self._rec_buf[self._rec_pos:] = 0.0
        self.layers.append(self._rec_buf.copy())
        self.layer_mute.append(False)
        self.n_complete += 1
        self._rec_buf = None
        self._rec_pos = 0
        # Don't reset play pos — keep layers in sync with ongoing playback
        if self.n_complete >= self.max_layers:
            self.state = _LS_PLAYING
            self.status_text  = f'▶ Playing  {self.n_complete} layer(s)'
            self.status_color = ACCENT
            try: self.event_q.put_nowait(('all_done', self.n_complete))
            except queue.Full: pass
        else:
            self.state = _LS_PLAYING
            self.status_text  = f'▶ Playing  {self.n_complete} layer(s)  — arm for layer {self.n_complete+1}'
            self.status_color = ACCENT
            try: self.event_q.put_nowait(('layer_done', self.n_complete))
            except queue.Full: pass
            # Auto mode: immediately start countdown for next layer
            if self.mode == 'auto':
                self._start_countdown()

    # ── audio callback ───────────────────────────────────────

    def process(self, in_block):
        """
        Called from inside the AmpProcessor callback (with amp.lock held).
        in_block: np.float32[N] — the amp-processed input signal.
        Returns: np.float32[N] — summed playback of all complete layers
                 (to be mixed into the output).
        Also records in_block into the current recording layer if active.
        """
        n = len(in_block)
        out = np.zeros(n, dtype=np.float32)

        # ── countdown state ──────────────────────────────────
        if self.state == _LS_COUNTDOWN:
            # inject beep into output
            rem_beep = len(self._beep_buf) - self._beep_pos
            if rem_beep > 0:
                take = min(n, rem_beep)
                out[:take] += self._beep_buf[self._beep_pos:self._beep_pos+take]
                self._beep_pos += take
            # tick down countdown
            self._countdown_pos -= n
            if self._countdown_pos <= 0:
                self._start_recording()

        # ── recording ────────────────────────────────────────
        if self.state in (_LS_RECORDING, _LS_OVERDUB) and self._rec_buf is not None:
            space = self.loop_samples - self._rec_pos
            take  = min(n, space)
            self._rec_buf[self._rec_pos:self._rec_pos+take] = in_block[:take]
            self._rec_pos += take
            if self._rec_pos >= self.loop_samples:
                # loop length reached — auto-commit
                self._finish_layer()

        # ── playback — all complete layers ───────────────────
        if self.layers and self.state in (_LS_PLAYING, _LS_RECORDING,
                                           _LS_OVERDUB, _LS_COUNTDOWN):
            space = self.loop_samples - self._play_pos
            take  = min(n, space)
            for i, layer in enumerate(self.layers):
                if i < len(self.layer_mute) and self.layer_mute[i]:
                    continue
                out[:take] += layer[self._play_pos:self._play_pos+take] * self.layer_vol
            if take < n:
                # wrap
                wrap = n - take
                for i, layer in enumerate(self.layers):
                    if i < len(self.layer_mute) and self.layer_mute[i]:
                        continue
                    out[take:] += layer[:wrap] * self.layer_vol
                self._play_pos = wrap
            else:
                self._play_pos = (self._play_pos + take) % self.loop_samples

        out *= self.loop_vol
        np.clip(out, -1.0, 1.0, out=out)
        return out

    @property
    def progress(self):
        """0.0–1.0 position within the current loop, for the progress bar."""
        with self.lock:
            if self.loop_samples <= 0: return 0.0
            if self.state in (_LS_RECORDING, _LS_OVERDUB):
                return self._rec_pos / self.loop_samples
            return self._play_pos / self.loop_samples

    @property
    def time_remaining(self):
        """Seconds left in current recording pass (or 0)."""
        with self.lock:
            if self.state not in (_LS_RECORDING, _LS_OVERDUB): return 0.0
            return (self.loop_samples - self._rec_pos) / SAMPLE_RATE


# ─────────────────────────────────────────────────────────────
# GUI
# ─────────────────────────────────────────────────────────────


import json, pathlib

SESSION_FILE = pathlib.Path.home() / '.solotone_session.json'
MIDI_MAP_FILE = pathlib.Path.home() / '.solotone_midi_map.json'

# Default directories — created on first run if absent.
# When frozen (PyInstaller onefile/onedir), __file__ points inside the
# temporary extraction folder, not next to the actual .exe — use
# sys.executable's folder instead so nam/irs/session persist run to run.
if getattr(sys, 'frozen', False):
    _APP_DIR = pathlib.Path(sys.executable).parent
else:
    _APP_DIR = pathlib.Path(__file__).parent
NAM_DIR   = _APP_DIR / 'nam'
IR_DIR    = _APP_DIR / 'irs'
PROFILE_DIR = _APP_DIR / 'profiles'
PEDAL_PRESET_DIR = _APP_DIR / 'pedal_presets'

# ── error logging ────────────────────────────────────────────
# Every uncaught error (in a Tk callback, the main thread or a worker thread) is written to solotone_error.log next to the app
# with the last UI actions that led to it; a hard crash (a fault inside Tk, Pillow or PortAudio) is written to solotone_crash.log
# by faulthandler. Nothing is shown on screen: look at those two files.
ERROR_LOG = _APP_DIR / 'solotone_error.log'
CRASH_LOG = _APP_DIR / 'solotone_crash.log'
_UI_TRAIL = collections.deque(maxlen=60)
_FAULT_FILE = None

def _trail(msg):
    """Remember a UI action, so an error report says what you were doing."""
    try:
        _UI_TRAIL.append(time.strftime('%H:%M:%S') + '  ' + str(msg))
    except Exception:
        pass

def _log_error(kind, exc_type, exc, tb):
    try:
        with open(ERROR_LOG, 'a', encoding='utf-8') as f:
            f.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')}  {kind}  (SoloTone v{VERSION_FULL}, Python {sys.version.split()[0]}) =====\n")
            f.write(''.join(traceback.format_exception(exc_type, exc, tb)))
            f.write('--- recent UI actions, oldest first ---\n' + '\n'.join(_UI_TRAIL) + '\n')
    except Exception:
        pass

def _install_crash_logging():
    global _FAULT_FILE
    def _hook(t, e, tb):
        _log_error('uncaught error', t, e, tb)
        sys.__excepthook__(t, e, tb)
    sys.excepthook = _hook
    try:
        def _thook(args):
            _log_error('error in thread ' + str(getattr(args.thread, 'name', '?')), args.exc_type, args.exc_value, args.exc_traceback)
        threading.excepthook = _thook
    except Exception:
        pass
    try:
        _FAULT_FILE = open(CRASH_LOG, 'a', encoding='utf-8')
        _FAULT_FILE.write(f"\n===== started {time.strftime('%Y-%m-%d %H:%M:%S')}  SoloTone v{VERSION_FULL} =====\n")
        _FAULT_FILE.flush()
        faulthandler.enable(_FAULT_FILE, all_threads=True)
    except Exception:
        _FAULT_FILE = None

def _ensure_dirs():
    NAM_DIR.mkdir(exist_ok=True)
    IR_DIR.mkdir(exist_ok=True)
    PROFILE_DIR.mkdir(exist_ok=True)
    PEDAL_PRESET_DIR.mkdir(exist_ok=True)
    for _code in PEDAL_PRESET_FIELDS:
        (PEDAL_PRESET_DIR / _code).mkdir(exist_ok=True)

# ─────────────────────────────────────────────────────────────
# Tone profiles — a whole recallable sound: NAM/IR paths, pedal chain,
# EQ/gate/gain, hum filter, and guitar tuning. Saved as a small JSON file
# with its own extension so it's clearly distinct from a session
# (session = "how the app was left"; a profile = "a sound worth naming
# and coming back to"). 'solotone_profile' is a format version, not the
# app version, so older profiles keep loading if this ever needs to grow.
# ─────────────────────────────────────────────────────────────

PROFILE_EXT             = '.stprofile'
PROFILE_FORMAT_VERSION  = 1

# Every PedalChain attribute a profile should capture. A plain list rather
# than hand-written save/load code per field, so adding a new pedal
# parameter later (or a whole new pedal) is a one-line addition here
# instead of touching the save/load logic itself.
PEDAL_PROFILE_FIELDS = [
    'mute', 'order',
    'comp_on', 'comp_thresh', 'comp_ratio', 'comp_attack', 'comp_release',
    'comp_makeup', 'comp_warmth',
    'wah_on', 'wah_mode', 'wah_range_lo', 'wah_range_hi', 'wah_pos', 'wah_q',
    'wah_auto_rate', 'wah_auto_depth',
    'wah_env_sens', 'wah_env_decay', 'wah_env_type', 'wah_env_dir',
    'fuzz_on', 'fuzz_mode', 'fuzz_drive', 'fuzz_vol', 'muff_tone',
    'dist_on', 'dist_mode', 'dist_drive', 'dist_tone', 'dist_vol',
    'od_on', 'od_mode', 'od_drive', 'od_vol',
    'pitch_on', 'pitch_semi', 'pitch_cents', 'pitch_semi2', 'pitch_level2', 'pitch_mix',
    'phaser_on', 'phaser_rate', 'phaser_depth', 'phaser_feedback',
    'chorus_on', 'chorus_mode', 'chorus_rate', 'chorus_depth', 'chorus_mix',
    'tremolo_on', 'tremolo_rate', 'tremolo_depth', 'tremolo_shape',
    'rotary_on', 'rotary_speed', 'rotary_slow', 'rotary_fast', 'rotary_depth', 'rotary_ramp', 'rotary_mix',
    'delay_on', 'delay_mode', 'delay_bpm_link', 'delay_note', 'delay_time',
    'delay_feedback', 'delay_mix',
    'reverb_on', 'reverb_type', 'reverb_mix', 'reverb_size', 'reverb_decay', 'reverb_damp', 'reverb_shimmer',
]

# Each pedal setting's factory value, read from a fresh PedalChain — what a
# setting returns to when a loaded profile doesn't mention it (see _apply_profile).
PEDAL_FACTORY_VALUES = {f: getattr(PedalChain(SAMPLE_RATE), f)
                        for f in PEDAL_PROFILE_FIELDS if f != 'order'}

# A scene is a variation of the loaded profile, the same idea as UltraRig's four scenes per preset: it holds what a
# player changes with a foot (which pedals are on, their settings, the EQ, the input/output level) and NOT what makes the
# rig itself (the amp capture, the cabinet IRs, the order of the chain, the gate, the hum filter, the tuner mute).
SCENE_PEDAL_FIELDS = [f for f in PEDAL_PROFILE_FIELDS if f not in ('order', 'mute')]

# Per-pedal mini-presets — a Tone Profile captures the whole chain at
# once; these capture just ONE pedal's own settings, reusable across
# different profiles (e.g. "my Klon settings" loaded into whatever amp
# you're using today). Derived from PEDAL_PROFILE_FIELDS by prefix rather
# than hand-listed again, so the two can't drift apart the way two
# separately-maintained field lists could — 'mute' and 'order' are
# chain-level, not any one pedal's, so they're deliberately excluded.
PEDAL_PRESET_FIELDS = {
    code: [f for f in PEDAL_PROFILE_FIELDS if f.startswith(prefix)]
    for code, prefix in {
        'comp': 'comp_', 'wah': 'wah_', 'fuzz': 'fuzz_', 'dist': 'dist_',
        'od': 'od_', 'pitch': 'pitch_', 'phaser': 'phaser_', 'chorus': 'chorus_', 'tremolo': 'tremolo_', 'rotary': 'rotary_',
        'delay': 'delay_', 'reverb': 'reverb_',
    }.items()
}
PEDAL_PRESET_FIELDS['fuzz'].append('muff_tone')  # Big Muff tone control — doesn't share the fuzz_ prefix

PEDAL_PRESET_EXT            = '.stpedal'
PEDAL_PRESET_FORMAT_VERSION = 1

# ─────────────────────────────────────────────────────────────
# App icon — the "Tally Light" mark, embedded as base64 PNG so the
# window/taskbar icon works from a single file with no extra assets,
# whether run from source or packaged into the Windows .exe.
# ─────────────────────────────────────────────────────────────

_APP_ICON_PNG_64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAATtUlEQVR4nO1beXBUR3r/uvu9eXPp"
    "QAiQsDHIBoERBb4PDhuWGGOHWDII2XF87Cbe1OYPZ6tsJ39kkwIqf2xcZe9WbWXL5fWmyrXGFCVx"
    "mcSxseNIwUDhA2SQYI0MSDE3QhIaSTPzru7Ur+c9eTwWNpedpFZf1dRoZl53f3f/vq9bRKM0SqM0"
    "SqM0SqM0SqM0Sn+QxL6PRZRSbPXq1aympoYdOHCALVy4cMTnWlpaqKamRq1cuVJhGGMM7//vFMBW"
    "rVoFITk+LFy40L9cQaC4lpYWgb9bWlrkmjVrtGKuKrN0FQiMNjU18XHjxrFFixZ5hb83NzeX9vf3"
    "T+SclymlKn3fnyCltPKEYaZp2lLKbiI6GY1Gexljp5YuXdpbONeqVauMwEvk1fAQ40oGNzY2Crg0"
    "YwxC++H3W7dunSGlnEtEtyql5vT19VUTUbkQAoIS59o5vkZSSvI8jzKZDDHGejZv3vw5Y2wfEe1h"
    "jO3au3fv79esWePlr4/3hoaG4bW/Dw9gjY2NPN8CW7dujRPRfCllrVJqvlKqJh6PC8aYFsh1XfJ9"
    "zaPMOYwa0XLQZMATF0IQlGUYORsNDQ1hzO855zuwJBFtr6urG8hXxuV4BbtUN8/X9ptvvjmPiB5X"
    "Si01TXMKmHUcR7+UUn6QyJhSiudkI/yN30ZmhjH9CtbDWBkqizFmRCIRwgvKtG37uBBim5Tyjbq6"
    "uubLVQS7mIcwaSh4Y2NjzLKsOiL6Med8ERiybRtCw7pYGP4dWnLYtUGwKpSE9wJh9QuCwWMCbykM"
    "FZ0AlVKYjJumyS3L0s97nrdLCPEb3/c3hV6Rz/NlK0ApxcPt6JVXXolXVlb+UCn1U8uyqsFkJpMB"
    "U36+6+aPh+AQAoziPZ1OU09PD507d45SqZSOdVA0GqXi4mIaO3YslZeXUyKR0ArJZrPDcxRQfiiJ"
    "WCzGoFTHcTqVUr9ijP3moYceSl+MItiFfsgfuGXLlkcZY/8QjUZnBtaG0Ho8LGKapgEm8Ru+D108"
    "Fovp+P/8889p3759dOTIEert7R0WLHwOY0JFjRkzhq6//nqaM2cOVVdXa+VAceFzGAOvAzmO4wUe"
    "p3VhmqbA89ls9jMiemHv3r2/W7NmjfwmJbCRvly1ahXHwE2bNt1hGMbPI5HIDyCIbdva2lgMb1gw"
    "Ho/DmsellP2GYcxE/FuWpZ3i008/xRZInZ2d2q3DpJbv/oUeEyZNKGTy5MnAEXTrrbfq57PZrIpE"
    "IszzvENEZJWUlEyBMm3blnkKwjMCynQcZ6dt239XX1+/PZdSvp4X2IWEb2pqWh2Lxf6ecy7S6XTo"
    "5iAVjUYFGHRd9wgR/SqbzXbE4/FfO44zBcKfPn2abdy4kdra2nS8g5nQehdKgMMM5SkHHgWFzJgx"
    "g1asWEHXXXedCpRwMp1O/3UkEinnnD9nGMb0IGRgZT0YiojFYgLfZzKZX7S3t/8NvodsF1RAY+Aq"
    "sHwsFvsQMSqlhPCYSEYiESQfMLabiP7ZcZz12Wy2qrS0dBdjbBznXLW2trJ169bR4OAgwTsuRuhv"
    "Uwb4gGs3NDTQXXfdpXxf22NgYGDg3scee6x1y5Yt9UT0bDQavTvw1Fwyxk7EGCsuLuapVGrJihUr"
    "3isMB56/IEAN3n3fvyHnkdILhFeJRALPHrZt+6nW1tZ5dXV1bwghxhcXF+8ionFCCH/79u3s1Vdf"
    "1dsghM+P88shjMUcyCV4f+211+jdd99FwgNvRYlEYntjY+PUurq6Da2trfMzmcyfSSkPJpNJLjGc"
    "cyEZ832lIAhkouv7+r4iMx8pBKCDYO+GQvx4PM4ymcwLe/bsmV5XV/c74PzGxkZkovWmaUJ4b8eO"
    "HQKWh7vD7cOt72pQuBNAqQit999/nxuG4QshkoZhNAKIodB6+OGH19XW1tYM2fbPkpEIs7JZGc9k"
    "WDST4UVDQyYxRrf95CeuyvN8nr/QxIkTGWJEKeViQSwMd3NdV3HOS2tqaq7Hc8D7nPNnksnkPb7v"
    "ex0dHcb69eu1pfJ3gatJ4ZzYIqGE/fv3wzO9RCJxMxJd6Nb/9tvfTq7s65tQ1NurioeGqGhoiCUH"
    "B2nimTPXqMWLrzv17LPjGaYLlMAKk19jY+NMy7LWKaVmB8CFSSmR8Vk2m806jvNTzvlGxlgX5zye"
    "yWTYSy+9xLC3w/pX0/IjUQivk8kkPf/886qkpAQG8z3TvCE6ODiv1HFejZtmUdZxVFYp5kqpDCRi"
    "zzs2qatrzaTOzvb02LEnEr/85QkogYXCr169Wm3atOkazvlH8Xi8MpPJyEOHDvHjx49TUVER3Xjj"
    "jX55eTl2BAz5jDE2w7IstXHjRrZt2zYNZDSCG8ZEKtBzoONL9Yr8cQVzwjADAwO0YMECevzxx5Xj"
    "ODBSR3EqNbXUsnjP+fP+kc5OUW1ZVJVIkMOYGqyoYGnOB6Z3dDxdcfLksX7L+qz05Zf7dKWB+AHu"
    "3rBhwy+Kiooqe3p63HXr1pl79+4NeFBAaeLJJ59UACe+78/A16dOnWK7du3SsZkTnhP5LpHnAffm"
    "PksfQUwUsXKCfJsiwmfsLLAwyiIioF/Mj8JIGHotrPnxxx/Tgvnz2cRJk1TccaqTnFPnsWPqvXfe"
    "EU+UldHc8nIS587pWe0TJ7zO2bOLOqZMeb6iq+uZkqKiyUTUx2F9xM/mzZsnEVGt67py27Ztxu7d"
    "u7WbIebgAefPn6e1a9eyVCoFIIItke3cuVNvd0IYOcbtLKlEMXm3zyN3SR05S+vIXbyM/Btn54Rz"
    "3ZxSLig8zz2DzHvjbD1Wz7GkTs+pksUAB3qtEHl+8MEHZBoGE+m0tG1bvfn22+z+RIIWTJlCzDBI"
    "BS/LdY2q9nYliG7rnD69mvr7zXPPPFOM5kK49d2USCQiqVRKtrW1MQifv40hwfX19dHp06cRDhwK"
    "2b9/v457Bde0bfKrZ5J3+3xS8QQxeAEwAOfkT5lKfnUNmTv+g1hvT84bdE1TILxjkxozltz5i0lO"
    "mEgMVgcPSKzXTiZ/+iwyPtpBouMASSuq124/eJB6urtpqmXxk2fPEqXT9IPqapKA5TmsnvNiKCGb"
    "lZW2Lc6VlU2rams7EBszpkh3cQIW4ogtaBH7eD5Uxd8AGChWKioq9Oeuri5d1AAYKTtL/pzbyLtn"
    "iXZTlh7KDTSEdl18VuXjyVm6nNT4CiIn+2WMh24P4cdXkPPAclLjJhBLDxL5Xm4OPII5haHX8Ofc"
    "rr3NME3tmUcOHybBORWXlNCEsjIS2DYv4GSm76N6Q5ECOb4ss/Lq7gtmXggPz8CjR48eBVgg5jrk"
    "z5hN3h0LiOxMLn6jUeKnjpE4sI/YYD/chyibJYpEyFm8jNSY8lyewFp4eR6p0jL9G57R8R9LEBsc"
    "0HNgLrKiQW7I6LX8mTcRg9KI6MjRo+QpRclYjERxMXUNDuoc5MN7gCPgichDnFMqkSDD9xUZBiCu"
    "fdEtMSSe8ePH62IG3nDy5EmCbaQVI2/2rTmm4XSMkbHzP0kcOkBMSVJWlLw779HhQbBiPEHeTXeQ"
    "2fzvQUeOaUv7s27WvxEsH0uQ6DhIxkfbiWUzpBgnf3oNeXfem2Mmm9FzGMc6yeg/TyfOnKEhKamU"
    "cyotK6O1+/fTz8GraeoQYkjIUtKJsWOpP5mkolQKVnbOJZOpS+oJolQNk09/fz/6VkTSI4bytnQs"
    "Md8js+Ud4ofatTCIXYSAsf3dnBKRDIHvs5lCHyPKpHNZvqiU+KE2MrZvIzIjpKKx3NZ3cJ/2Nnfh"
    "UlKGSbynWytOGIJS/f3UpxSVcE7jS0po58AArWlvp7qJE2lSLEZDnkc7enupZNo0qsRyUpp07Njp"
    "qqam7EUrIISiCAfkCOABrQDPJ/OD97Rw7Owp4kcP5SwJd8ULUWZGyNj9X8QGUqQArg60EhlmsCUq"
    "IpTJbXt00tO/t+/VY/TYEFjFEsSPdpCJ+mDidSSgZNsmLgyyMxkt5FBJCUUjEUqaJh1Ipai9v1//"
    "baPE5pz+HLkQpjfNHrZ7dy8Ko0vygLBBiXDAS2cLJL1Un87wCns2Yjh/r88DQ6J1d5CJIl9PglIW"
    "/M4L5slhCd51mMSRQ9oLFNhXUu9W0vMoG4vRADCJlFRsWfrdk5IMzrUihFLkWBadmDDhNKYcN24c"
    "uyQF5PfqsGPovImXwF4bWPSbgI4V+1KYQoISvvL7CPNgboRFJABLBR0lZPQeKamtv5+uQ92AzjK2"
    "YSkpJSX1xeNkFhWR5/vDyd+4WOGDxsJwSwr1ObagYcYuBuqOJPil/F6wFgSHUYAH8AI5mQylPY+6"
    "cLaA3IFnsC0aBmUMI7c9BoYEfQMs+ypBcAiMdywG7A/XG2nb/D4JCgAvMIjmsb9fC24i2QZbIMjA"
    "5xGMxC92IbjY2bNnNR4A+KmsrBwOif8tCj0A+ARGwd9nzpzR4VQo6oX8k+dNFvbSvvYQvkMCBAwe"
    "GhrSyqiqqrrgEVduZv7VRHe5hDn0OheeC7wgJyFEgU/A64XkyE35JWM873ccTn7lOCp/IOIe0PfU"
    "qVP6MxYFLoBHfDUMkKAkMezruvi5AiVgLCAr5kJVWTAXLI5CberUqZoneCg8ALwWKgAKwvdBfWMP"
    "K6ClpUVnHill+9DQkI8G4rRp07SlMSjM+Nj7EWcQGgciqAtqamqGzwKGhQejQIc33UGy8tocQgwh"
    "76UIHlSXckIleTfdqQusYfgchCTWnj59Ok2YMAG4RJWWlurqFbyGvMOYkOWGG26gsrIyHsiFA1fq"
    "7u5WuguE/l9DQ8NhKWUzytxly5a5mBhJDwPQfMCEjzzyCOAwFMZ831fz5s0r6ALl9nx3wR+Re/dC"
    "cu/7E43ZtRICLP6tFIIfFFgz55C7pJbcu+/VCFAjxWAtWBg8oSkSnFOg+6seeeQRBZ7AM8AaEOuU"
    "KVOotrbWQ1fbcZxP9u/f/2nYBmDBZPp0ZcOGDTMjkciHkUgkMTAw4H7yyScCHSEUQLfccoucNGmS"
    "8DwP/QB0Gcqj0ah6/fXX2Y4dO7Qr+q5HFDHJrnuMyAAgkrqIQflqfPSBxvC6FIaQhTEagCFUhRij"
    "C57ps770ICKKbHmDGBCoadLQ4CB4oqefflq5rouOUI8QYizc/OTJk96ePXvQCtfJ+vbbb4dnm67r"
    "eo7jzF+5cuWHYXuchesHXWC5fv36RfF4fG08Hp8I184/m4PLZbPZf/Q87w3DMNoNw+B9fX3sxRdf"
    "ZNA2ig/loC9QQ968xUSemytpo3FifT0k2veS6Dqcqwx5XliEe3vEIr9qGvmzbtF9AcqmNcgCbDY+"
    "3J6rBxDHvq+t/9xzz2EH8KWU3LbtW0zTXGya5osI1Xze4SHpdLonnU7/6NFHH/3XUFYqTK3hD42N"
    "jRWWZf2V7/tLcKNDKZUWQuz1ff9f6uvr9VH0xo0bX0gmk38Lrba2tho4D0DTRNsVsVtVTe7cRbo0"
    "1pYHvDVMYr3dxI//N/HuMzkBQdEYyXEVJK+ZTGpsUCq7jv4eyjJ3NRPv7NCewRnTXainnnqK5s6d"
    "6wkhjMHBwVfr6+v/ElM1NTXNjUQiT3uedwcRJRljZ4UQ79u2/XJDQ8MXhQcjrDAE87UD6ujosKZN"
    "m+aE52rhrQx4pGmaHxmGMQuHIm+99ZbYsmWLDgVd4qCMHTOWvLmLdPGiBcKugBJVw+agzwcK+4fw"
    "mPAZM0Ls1DEtPOs9p5UBVIeYfuCBB2j58uW+53nC9/0uxtjNrusOFF7RAe/V1dXDGX+kQ1L2TZeT"
    "8i845V9HCZXU1NRUY1nWh77vx03TVFu3buVvvfWWzsSoFCXiGVj8hhk6oamycTnBkSu+1hJjOcEZ"
    "1wKLg5+SOPJZrp5H3pBSJ7b77ruP6uvrJbZfHI5ks9kF+TE9wrUZ1tzcLIJLVl/D2mwkBRQqI8RI"
    "+d/nLfjHsVhsi+u6IhKJqObmZr5582bdgYnieAwlLhJZNEb+pCqSk6p0e0zX+bA8CJWlnSXWfYb4"
    "sU4Sx7p0eDC4vBCUDWqQZcuW0f333y/RkEFGT6fTf9rQ0LD+Asffw6fY3yQfoyug5uZmAy7X1NRU"
    "a1nWBimlYZqmPinasGGD7hsiIZkoVKCIoIWlmyWxBCldwLCc8Jkh3dAEiNUWF4Jcx9HCX3PNNbA6"
    "zZo1y7dtWwCsZTKZJ1auXLk25OFyZWBXooACJSy2LGutEKICh6q2bfOdO3dytK2BzpCNzQjODXmu"
    "KMGWF4YB4h/ZGq0v6ZOLDrPvo14nYI358+fjcBbhaEgpz9u2/cOVK1e+eaXCg65KKYe7e7i+tnbt"
    "2snFxcWvmKZ5P9zUMAyvv7+ft7W1cdwQ+eKLL3QcQzh4Qv4dIRCOsIA5rr32Wpo9ezZuicgxY8Yg"
    "3vUFKdu2P7Bt+8cNDQ2HrobwoKtWy+bH4ebNm/9CCPEz0zSrApSIM30fmOH06dO8u7sb2Rwnzvl3"
    "hBQsXllZKcvKypTARg/fyEHeE4yxf6qtrf015rrYC1AXQ4yuIoVnjMGlqpKKiooniOhHSqlbIGRI"
    "waWJ/GuvSLT5RZoGXUqpdsbYa77vv7Z8+fKecI2RsvnlEqPvgAosxLZu3XqXlPIBKeUCKSWus4zH"
    "/aKckXNVHY7kGGPdnPMOXIYUQrydyWR25V3Pu2pWzydG3+0NcZF/tRXU3NycTKVSFaglPM8rCsw+"
    "YFlWD2Ps9IMPPpgqeN64kgvX/xeIwXoQJLh98q2Kw7MBoPnO+22MvmfK/9+B/O8PHDigwvzxffM0"
    "SqM0SvQHS/8Djpgj1oWwLAsAAAAASUVORK5CYII="
)

_APP_ICON_PNG_32 = (
    "iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAYAAABzenr0AAAH6ElEQVR4nO1XaWxU1xU+975lZh5j"
    "42Vm7FjGwlsbs9gywg0KtAJRAkUsKtgDSAn50SK1Yf0DbfljW0hVVRVEExmJH5Ea0QbbUxmKBKUo"
    "saEBqoSGrRgMOKaGOMWz2eOZN3jeck913tiNcWhL2/yo1B7pztx331m+e7Z7H8D/6X+d2L8qgIis"
    "paWFzZ079ynZ3t5ebGlpQcYYfukgOzs7pZ6eHrm5uZn/M2biIV6SeZ4Nsn+kaOnSpXzZsmXW1PVT"
    "p05piFiEiIVCCDetIWJGluWo2+0Or1y5Up/KT2DOnz8vWltbxXMBQEQWCoV4MBi0JxWMjY29hIjL"
    "EXEJItYIIQKSJKmSRJsEsG0bLMsyOedhzvkdzvklzvn7T548+TAYDBrEQx5pamoS00PEpj4Q06Th"
    "EydOzOacv4aImzjnc10uF5im6fCRYURE27YdZZxzRoOAECmKAoZhELA7jLGQaZrvNDY2Dky3MR0A"
    "zfHYsWOlubm5exFxq9frzaMX8XgcJUmyNU1jkUiE9fX1scHBQZZIJBzB3NxcKCsrw5qaGgwEAphO"
    "pwmcVFBQ4OjXdT3BGDtmGMbPGhsbB7/ggebmZt7S0gJdXV3fVxSlVdO0QkQkwUgmkzmnadorlmX5"
    "zp49C5cvX2ajo6NZYZbFT7xEM2fOhEWLFuHq1atBVdW4rutnVVX9ptfrLSLetK6PmIZxoODWrbfO"
    "Azh5wRCRU1xOnjxZI8tyr2U5OfdYkqRfplKpN71e7+F0Ov3ttrY27O/v55qmgSzLz8onJxd0XYeK"
    "igqxfft2lpOTczqZTL7h1bSdFsCrAPCCW1UhYVnzN69bd6uzo0PioVDIcX0ymSQFwuPxUHhb1q5d"
    "u9fj8Wx3u90bDh8+LAYePOAz8/NBkmUQQjxzMEkC4hl8+JAfOnRIKIqyxuPx7F27fv0+LZ3en2ea"
    "QhkdFV/55JMyhgi9TU3IyP2zZ89W/X5/KJVKrRkaGhLl5eXjlC+qqm45fvy40nPhAsvTNGZlMgCc"
    "ASgq+Z98PxHIiblpAAgE2eWCRDqNi19+GV/bulXIyeQxJZUKWvG4VuL1sjTn1xf0939XOXjwmhPE"
    "M2fO7NR1/c0DBw7Y8Xhcqqurg927d8P9+/fh4KFDoKAAURgA4SsCpieBf/Yoa5hnyxAEJTWCKCkD"
    "nJEDPPoYpFgUMoiwZ88e+NqsWfBRVxcEFQWKXS57vKxMuu3xvL2go2OfE0xVVRd3d3eL4eFhzM/P"
    "h3v37mEsFhPXrl/nRirFpJeWgNGwGNDldnYo3b8NysX3JwwDgCyDuXg52NVzHA+xzDioVy6B+dFF"
    "uHn1KpS73XaZrvPisjJmGga4h4eFVlLyItTX5zmtlYLOGOOT9VtaWspm5ORI/b29jL84D4xlq4DF"
    "IqCe/jXIf/oY7Dl1YH5jBYAQlHlgLlnurNE74iFeY+kq4HPq4H5fH7g9HimqaUxkMk6PsGfM4ClN"
    "YzA0NP5UOlM5UTKRFyzThMRYAqR8FeDebZA/eA/42CjwwQEAqhTO/9ZFWHIM5D9eAvkPF4AJG3gs"
    "DOaSFc58JJmEcUmCPwsBrbdvw2yPB7TaWqjIzR2HU6eGnwJAtUogqMwEtVfGQfp0EKShh4DU/bQZ"
    "zq7lKx9MuF7J/l25mH1WVUAClsmAeu43YNOGNA10WYYxVYXeaBR+LwSsqqmBIp9vlAHYDgDqA5PG"
    "nYaRTjuucrvdoKfTIClKNssns56qIOuyLz7TIBAE2LSAWrhHVWEwkYAH6bQTsseMgamqjv/4xOa5"
    "ZVkOCFVVIRwOUyiwuLjYCYXDSfG2zM9LbtL4VMP0jnioJwBFyoRAIEDrGA2HQVYUMMkrlkXvPweA"
    "iMnCwkKWTqft8fFxjEQitmEYbN68eWhPKCN3Y4E/W+uOJOUAqWHZOZFhZHkUFRggWJYNjg7bZuFw"
    "2M5kMnRO2AWF1OnRObY5/SQSiV9Q7W/ZssVVVVXFtm3bJlFHrK2tZUXFxWikkiCqayDT9DrYdQ2O"
    "G2H8STYZadDctsGuWwiZxtdBfHUumLoOvoAf6uvrmcvlEqSzurqaBYNBtaGhgTb7thN+6oR0KHR1"
    "dW3Izc3db9t2EQBcj0ajP87Pz3/nxo2b1W/9/LCd80KJZHx9BdizyoE/HADpzg3g8Sj1H8ACH1hz"
    "6kCUVYD06AGoF9+D5Gefiu+9sZ0tXLjwUSwW2xQIBH6AiA2KooRHR0d/unHjxnay7Xg32wayFwW6"
    "8axbty5N83fffXdFUVHRua4TJ+yuzg7mnZnHYcEiMGtqQWheYAZ1bABU3cDTOih9N4Bd/RCSIyNi"
    "7YYNuHnTJikaja4JBoOnp+ueatOhiTucQ4Ts6NGjTo11dHRs6+7uxh/t349VVVVmqd8vKubNx6rV"
    "67Hy1e84g+a0Vhrwi8rKSnPvvn3Y09OD7e3tO0kH6aJT91m2GEyjqciam5vl1tZWq729vcnn8x2J"
    "xWK+3579Hdy8+rE9Eo2gZWavi9Q38nw+Nr++XvrWqlXg9/tHotHozs2bN/9qUsd03X8XwHSavEK1"
    "tbXNqqys/CHnfNN4JlMYj8chkRhzDiG6ERUWFILb7RpBxNDdu3d/smvXrgfTr1//9ndB5xRFR44c"
    "CZSXly9RFKVeCFFCWwKAv5imeW1gYODijh07Hk+X+VIIEZ3vg+cB+zzfD//Rl1EoFOJ+v/8p2Ugk"
    "gs+6dv/X018BfP8mZuyqdf8AAAAASUVORK5CYII="
)


def _set_app_icon(root):
    """Best-effort: set the window/taskbar icon from the embedded PNGs.
    Never fatal — a handful of odd Tk builds lack PNG PhotoImage support."""
    try:
        icons = [tk.PhotoImage(data=_APP_ICON_PNG_64),
                 tk.PhotoImage(data=_APP_ICON_PNG_32)]
        root.iconphoto(True, *icons)
        root._icon_imgs = icons  # keep a reference — Tk drops it otherwise
    except Exception:
        pass

# ─────────────────────────────────────────────────────────────
# App — redesigned layout
# ─────────────────────────────────────────────────────────────

class App(tk.Tk):
    def __init__(self):
        global ACCENT, BG   # possibly overwritten below by a saved custom theme
        super().__init__()
        _install_crash_logging()
        _pick_ui_font()
        self.title(f'SoloTone  v{VERSION_FULL}')
        _set_app_icon(self)
        self.configure(bg=BG)
        self.geometry('1180x860')
        self.minsize(980, 640)      # the tuner's cards need about this much width

        self.beat_q  = queue.Queue(maxsize=16)
        self.metro   = Metronome(self.beat_q)
        self.tuner   = Tuner()
        self.tone    = TonePlayer()
        self.amp     = AmpProcessor()
        self.looper  = Looper()

        self.amp.looper = self.looper
        self.amp.tuner  = self.tuner
        self.amp.metro  = self.metro
        self.tuner.amp  = self.amp
        self.metro.amp  = self.amp

        self.a4         = tk.DoubleVar(value=440.0)
        self.trans_var    = tk.StringVar(value='C  (Concert)')
        self.tuning_var   = tk.StringVar(value='Standard (EADGBe)')
        self._updating  = False

        # Collapsible Settings/Pedals section state (title -> collapsed bool)
        # and the saved theme colors — both pre-read here, before _style()/
        # _build() below draw anything, so a collapsed section doesn't
        # visibly open then snap shut, and the very first paint already
        # uses any custom accent/background instead of flashing the
        # factory colors first. _load_session() only re-checks the rest
        # of the file later, after the UI already exists.
        self._section_collapsed = {}
        self._insp_open, self._insp_sel, self._insp_h, self._insp_max = ['amp'], 'amp', 260, False
        # title -> outer section frame, and group name -> [titles] — built
        # fresh by every _sec() call as tabs are (re)built, never cleared
        # elsewhere, so a single-tab rebuild (_rebuild_pedals_ui) leaves
        # other tabs' entries alone and a full rebuild naturally
        # overwrites every entry as each tab is reconstructed.
        self._section_outer_by_title = {}
        self._section_groups = {}
        try:
            with open(SESSION_FILE) as f:
                _early_session = json.load(f)
            self._section_collapsed = _early_session.get('section_collapsed', {})
            _pp = _early_session.get('pedal_panel') or {}
            self._insp_open = [c for c in _pp.get('open', ['amp']) if c in PEDAL_SECTION_TITLES or c in RIG_TILES]
            self._insp_sel = _pp.get('sel') if _pp.get('sel') in self._insp_open else (self._insp_open[-1] if self._insp_open else None)
            self._insp_h = max(150, int(_pp.get('h', 260)))
            accent = _early_session.get('theme_accent')
            bg     = _early_session.get('theme_bg')
            if _valid_hex_color(accent) or _valid_hex_color(bg):
                if _valid_hex_color(accent): ACCENT = accent
                if _valid_hex_color(bg):     BG = bg
                _recompute_derived_theme()
        except Exception:
            pass

        # Enforce the Pedals accordion's "exactly one open" invariant
        # before first paint — covers a fresh install (no saved state at
        # all), and a session file saved before this feature existed
        # where the ordinary independent-collapse mechanic could have
        # left more than one of these 8 titles open at once.
        pedal_titles = list(PEDAL_SECTION_TITLES.values())
        open_titles = [t for t in pedal_titles
                       if not self._section_collapsed.get(t, t != DEFAULT_OPEN_PEDAL_SECTION)]
        keep_open = open_titles[0] if open_titles else DEFAULT_OPEN_PEDAL_SECTION
        for t in pedal_titles:
            self._section_collapsed[t] = (t != keep_open)

        # Same invariant for the I/O & Levels tab's accordion.
        io_open_titles = [t for t in IO_SECTION_TITLES
                           if not self._section_collapsed.get(t, t != DEFAULT_OPEN_IO_SECTION)]
        io_keep_open = io_open_titles[0] if io_open_titles else DEFAULT_OPEN_IO_SECTION
        for t in IO_SECTION_TITLES:
            self._section_collapsed[t] = (t != io_keep_open)

        _ensure_dirs()

        # Path tracking — updated whenever a file is loaded, saved to session
        self._current_nam_path  = None
        self._current_ir_paths  = [None] * MAX_IR_SLOTS
        # Last folder browsed in each file dialog, so it reopens there next
        # time instead of always resetting to nam/ or irs/
        self._last_nam_dir = None
        self._last_ir_dir  = None
        self._last_profile_dir  = None
        self._current_profile_path = None
        self._scene_reset()
        self._live = None                  # Tank-G live mode, see _live_start
        self._live_state = 'off'           # off | starting | live | stopping | error
        self._live_q, self._live_ev = queue.Queue(), queue.Queue()
        self._live_sig = self._live_last = self._live_seen = None
        self._live_restart = False
        # code -> preset name last saved/loaded for that pedal, or None —
        # survives _rebuild_pedals_ui() (a full tab rebuild, the same
        # mechanism a Tone Profile load already uses) since it lives here
        # on the App instance, not on any one widget that gets destroyed.
        self._pedal_preset_name = {code: None for code in PEDAL_PRESET_FIELDS}

        # MIDI controller mapping (Settings tab) — {('cc'|'note', number): target_id}
        self.midi_q = queue.Queue(maxsize=256)
        self.midi_ctrl = MidiController(self.midi_q)
        self.midi_mappings = {}
        self._midi_learn_target = None
        self._midi_pending_press = {}   # ('cc'|'note', number) -> {'timer', 'fired_long'}, while a pad is held

        # LPD8 mk2 pad LED feedback (experimental, off by default) —
        # lpd8_led_var itself is only created if HAS_MIDI (Settings tab,
        # MIDI Controller section), so every reader of it goes through
        # getattr(self, 'lpd8_led_var', None) rather than assuming it exists.
        self._lpd8_flash_until = {}   # pad index -> time.monotonic() deadline, for trigger-pad flashes
        self._lpd8_last_colors = None   # last 8-tuple sent, so unchanged state isn't resent every poll
        self._load_midi_mappings()

        # Keyboard keybind mapping (Settings tab) — {keysym: target_id},
        # same shape as midi_mappings but keyed by Tk keysym instead of a
        # (kind, number) pair; loaded from the session file in
        # _load_session() since it travels with the player's setup, not
        # with a particular Tone Profile (see KEYBIND_MAPPABLE_TARGETS).
        self.keybind_mappings = {}
        self._keybind_learn_target = None
        self._keybind_pending_press = {}   # keysym -> {'timer', 'fired_long'}, while a key is held
        self._keys_down = set()            # keysyms currently held, to swallow OS key-repeat

        # IR per-slot labels (user-editable)
        self.ir_label_vars = [tk.StringVar(value=f'IR {i+1}') for i in range(MAX_IR_SLOTS)]

        # Recording / re-amp state (see _tab_record). rec_var mirrors "a take
        # is running" so a mapped pad's LED can follow it like any toggle.
        self.rec_var        = tk.BooleanVar(value=False)
        self.rec_var.trace_add('write', lambda *_a: self._lpd8_refresh_leds())
        self.rec_dry_var    = tk.BooleanVar(value=True)
        self.rec_loop_var   = tk.BooleanVar(value=False)
        self.reamp_norm_var = tk.BooleanVar(value=False)
        self.reamp_src_var  = tk.StringVar(value='')
        self._rec           = None      # the Recorder of the take in progress
        self._rec_dir       = None      # chosen on the first take; saved in the session
        self._rec_takes     = []        # this run's finished takes, oldest first
        self._rec_meter_db  = -90.0
        self._tn_idx = None        # tuner: string currently shown, its challenger and how often it won
        self._tn_cand = None
        self._tn_cand_n = 0
        self._tn_silent = 0
        self._rec_amp_was_running = False
        self._reamp_dir     = None
        self._reamp_job     = None
        self._reamp_result  = None

        self._style()
        self._build()
        self._load_session()

        if sd is None:
            self.after(100, lambda: messagebox.showwarning(
                'Audio unavailable',
                f'sounddevice/PortAudio not loaded:\n{_SD_IMPORT_ERROR}\n\n'
                'Check that PortAudio is installed and, on Linux, that your sound server '
                '(PipeWire or PulseAudio) is running. Then restart SoloTone to use audio features.'))

        self.protocol('WM_DELETE_WINDOW', self._close)
        self._poll_beats()
        self._poll_tuner()
        self._poll_amp()
        self._poll_looper()
        self._rec_tick()
        self._poll_midi()
        # Restore file paths after UI is fully ready
        self.after(200, self._restore_file_paths)
        # Reopen the last-used MIDI port, if any and if it's still present.
        # Deferred via after() rather than run synchronously here — see
        # _auto_reconnect_midi()'s docstring for why.
        self.after(250, self._auto_reconnect_midi)
        self.after(self.LPD8_RESEND_MS, self._lpd8_tick)

    # ── style ────────────────────────────────────────────────

    def _style(self):
        s = ttk.Style(self)
        try: s.theme_use('clam')
        except: pass
        for name, bg_, fg_, font_ in [
            ('TFrame',     BG,    FG,     (FF,11)),
            ('P.TFrame',   PANEL, FG,     (FF,11)),
            ('TLabel',     BG,    FG,     (FF,11)),
            ('P.TLabel',   PANEL, FG,     (FF,11)),
            ('Dim.TLabel', PANEL, DIM,    (FF,10)),
            ('TNotebook',  BG,    FG,     (FF,11)),
        ]:
            s.configure(name, background=bg_, foreground=fg_, font=font_)
        s.configure('TNotebook.Tab', background=PANEL, foreground=FG,
                    padding=(9,8), font=(FF,10,'bold'))
        s.map('TNotebook.Tab',
              background=[('selected', ACCENT)],
              foreground=[('selected', ACCENT_DARK)])
        s.configure('Go.TButton',  font=(FF,12,'bold'), padding=(14, 7))
        s.configure('TButton',     font=(FF,10), padding=(10, 3))
        s.configure('TCombobox',   font=(FF,11))
        s.configure('TSpinbox',    font=(FF,11))
        s.configure('TEntry',      font=(FF,10))

        # clam's default Checkbutton/Radiobutton draw their whole label
        # area (not just the indicator box) in the theme's stock light
        # background unless told otherwise — same underlying issue as
        # the unstyled TButton fill, just never noticed until the rest of
        # the theme got dark enough for it to stand out as a visible
        # light-grey box behind every checkbox/radio in the app.
        for name in ('TCheckbutton', 'TRadiobutton'):
            s.configure(name, background=PANEL, foreground=FG, focuscolor=PANEL,
                        indicatorbackground=BG_WELL, indicatorforeground=ACCENT,
                        upperbordercolor=DIM, lowerbordercolor=DIM)
            s.map(name,
                  background=[('active', PANEL)],
                  foreground=[('disabled', DIM)],
                  indicatorbackground=[('selected', ACCENT), ('!selected', BG_WELL)])

        self._setup_rounded_buttons(s)
        self._style_controls(s)
        self._setup_folder_tabs(s)
        self._setup_cards(s)
        s.configure('Treeview', background=PANEL, fieldbackground=PANEL, foreground=FG, rowheight=24,
                    borderwidth=0, font=(FF, 10))
        s.configure('Treeview', bordercolor=PANEL, lightcolor=PANEL, darkcolor=PANEL)
        s.configure('Treeview.Heading', background=BG_WELL, foreground=DIM, font=(FF, 9, 'bold'))
        s.map('Treeview', background=[('selected', ACCENT)], foreground=[('selected', ACCENT_DARK)])

    def _style_controls(self, s):
        """Dark, consistent looks for the controls that used clam's light defaults: drop-down boxes, sliders, scrollbars,
        progress bars, entry fields and pop-up menus."""
        field, edge, face = '#1a2026', '#3a4650', '#2a333b'
        s.configure('TCombobox', fieldbackground=field, background=face, foreground=FG, arrowcolor=ACCENT,
                    bordercolor=edge, lightcolor=edge, darkcolor=edge, selectbackground=field, selectforeground=FG,
                    padding=(6, 3), arrowsize=13, font=(FF, 10))
        s.map('TCombobox', fieldbackground=[('readonly', field), ('disabled', '#15191d')],
              foreground=[('disabled', '#6b747c')], background=[('active', '#36424c'), ('readonly', face)],
              bordercolor=[('focus', ACCENT), ('active', _scale_color(ACCENT, 0.85))],
              arrowcolor=[('disabled', '#4a525a')], selectbackground=[('readonly', field)], selectforeground=[('readonly', FG)])
        # without Pillow the gradient images are skipped and clam's own button is used: keep it dark and readable
        s.configure('TButton', background='#2c353d', foreground=FG, bordercolor=edge, lightcolor='#38434d', darkcolor='#20272d')
        s.map('TButton', background=[('active', '#35404a'), ('pressed', '#1e242a'), ('disabled', '#202428')])
        s.configure('TEntry', fieldbackground=field, foreground=FG, bordercolor=edge, lightcolor=edge, darkcolor=edge,
                    insertcolor=FG, padding=4)
        s.map('TEntry', bordercolor=[('focus', ACCENT)])
        s.configure('TSpinbox', fieldbackground=field, background=face, foreground=FG, arrowcolor=ACCENT,
                    bordercolor=edge, lightcolor=edge, darkcolor=edge, insertcolor=FG)
        for orient in ('Horizontal', 'Vertical'):
            s.configure(f'{orient}.TScale', background=PANEL, troughcolor='#12171b', bordercolor=edge,
                        lightcolor=ACCENT, darkcolor=_scale_color(ACCENT, 0.7))
            s.map(f'{orient}.TScale', background=[('active', _lighten_color(PANEL, 8))])
            s.configure(f'{orient}.TScrollbar', background='#2f3942', troughcolor='#12171b', bordercolor='#12171b',
                        lightcolor='#2f3942', darkcolor='#2f3942', arrowcolor=DIM, gripcount=0, relief='flat')
            s.map(f'{orient}.TScrollbar', background=[('active', '#44525e'), ('pressed', ACCENT)])
            s.configure(f'{orient}.TProgressbar', background=ACCENT, troughcolor='#12171b', bordercolor='#12171b',
                        lightcolor=ACCENT, darkcolor=_scale_color(ACCENT, 0.8))
        s.configure('TSeparator', background=edge)
        if HAS_PIL:                                      # a round accent thumb instead of clam's ridged slider
            App._thumb_generation = getattr(App, '_thumb_generation', 0) + 1
            gen = App._thumb_generation
            im = _rounded_rect_image((36, 36), 18, _lighten_color(ACCENT, 6), _scale_color(ACCENT, 0.55), 2)
            th = ImageTk.PhotoImage(im.resize((16, 16), Image.LANCZOS))
            thd = ImageTk.PhotoImage(_rounded_rect_image((36, 36), 18, '#3a4650', '#2a333b', 2).resize((16, 16), Image.LANCZOS))
            _UI_IMAGE_REFS.extend([th, thd])
            s.element_create(f'Thumb{gen}.slider', 'image', th, ('disabled', thd))
            s.layout('Horizontal.TScale', [('Horizontal.Scale.trough', {'sticky': 'nswe', 'children': [
                (f'Thumb{gen}.slider', {'side': 'left', 'sticky': ''})]})])
            s.layout('Vertical.TScale', [('Vertical.Scale.trough', {'sticky': 'nswe', 'children': [
                (f'Thumb{gen}.slider', {'side': 'top', 'sticky': ''})]})])
        # classic Tk widgets and the pop-up lists inside combo boxes
        for pat, val in (('*TCombobox*Listbox.background', field), ('*TCombobox*Listbox.foreground', FG),
                         ('*TCombobox*Listbox.selectBackground', ACCENT), ('*TCombobox*Listbox.selectForeground', ACCENT_DARK),
                         ('*TCombobox*Listbox.font', (FF, 10)), ('*Menu.background', '#1c1c1c'), ('*Menu.foreground', FG),
                         ('*Menu.activeBackground', ACCENT), ('*Menu.activeForeground', ACCENT_DARK), ('*Menu.relief', 'flat'),
                         ('*Menu.borderWidth', 1)):
            self.option_add(pat, val)

    # The notebook's tabs, drawn as the tabs of a file folder.
    _TAB_IMG_SIZE = (60, 28)    # source image (px); ttk stretches its flat middle to each tab's width
    _TAB_SLOPE    = 7           # how far the sides lean out towards the bottom
    _TAB_RADIUS   = 4           # the rounded top shoulders
    _TAB_GAP      = 1           # blank px each side of a tab: 2 px between neighbours
    _TAB_PAD      = (11, 5, 11, 3)   # text padding (left, top, right, bottom), the SAME in every state (see below).
                                     # Top is 1 px more than bottom because the label's own line box leaves extra room
                                     # under the baseline: measured, this makes the gap above the capitals equal the gap below.
    _folder_tab_generation = 0

    def _setup_folder_tabs(self, style):
        """Make the notebook tabs look like the tabs of a file folder: flat
        tops with rounded shoulders, sides that slope out at the bottom,
        and a 2 px gap between neighbours. The selected tab keeps the
        accent colour with dark text and runs into an accent-coloured edge
        around the panel, like the front folder in a drawer. Unselected
        tabs sit behind it in the panel colour and lighten on hover.

        The 'clam' theme gives a SELECTED tab less padding than the rest
        (4 px top instead of 8), which is what made the selected tab look
        smaller than its neighbours: every state is pinned to the same
        padding here so they are all the same size. That part works
        without Pillow; the folder shapes need it (drawn as small 9-slice
        images, the same way the rounded buttons are), and without it the
        tabs keep clam's plain rectangles."""
        pad = self._TAB_PAD
        style.configure('TNotebook', tabmargins=(2, 2, 2, 0), background=BG)   # 2 px above the tabs, none below
        style.configure('TNotebook.Tab', padding=pad, font=(FF, 10, 'bold'))
        style.map('TNotebook.Tab',
                  padding=[('selected', pad), ('!selected', pad)],
                  expand=[('selected', (0, 0, 0, 0)), ('!selected', (0, 0, 0, 0))],
                  background=[('selected', ACCENT), ('active', _lighten_color(PANEL, 14))],
                  foreground=[('selected', ACCENT_DARK)])
        if not HAS_PIL:
            return
        App._folder_tab_generation += 1
        gen = App._folder_tab_generation
        edge = _scale_color(FG, 0.5)

        def img(fill, outline):
            photo = ImageTk.PhotoImage(_folder_tab_image(
                self._TAB_IMG_SIZE, fill, outline, BG,
                self._TAB_SLOPE, self._TAB_RADIUS, self._TAB_GAP))
            _UI_IMAGE_REFS.append(photo)
            return photo
        normal, hover = img(PANEL, edge), img(_lighten_color(PANEL, 14), edge)
        selected = img(ACCENT, _scale_color(ACCENT, 0.6))
        lr = self._TAB_GAP + self._TAB_SLOPE + self._TAB_RADIUS + 1     # the left/right 9-slice border
        style.element_create(f'FolderTab{gen}.tab', 'image', normal,
                             ('selected', selected), ('active', hover),
                             border=(lr, self._TAB_RADIUS + 2, lr, 0), padding=(0, 0, 0, 0),
                             sticky='nsew')   # padding 0: by default ttk would ADD the border width to the text padding
        # no 'Notebook.focus' element: that is the dashed rectangle clam draws inside the focused tab
        style.layout('TNotebook.Tab', [
            (f'FolderTab{gen}.tab', {'sticky': 'nswe', 'children': [
                ('Notebook.padding', {'side': 'top', 'sticky': 'nswe', 'children': [
                    ('Notebook.label', {'side': 'top', 'sticky': ''})]})]})])
        # the panel's own edge, in the accent colour, so the selected tab joins it
        style.configure('TNotebook', bordercolor=ACCENT, lightcolor=ACCENT, darkcolor=ACCENT)

    # Rounded panels. A card is a ttk.Frame whose look is a 9-slice rounded-rectangle image, with a plain tk.Frame
    # (the "body") packed inside it with padding wider than the corner radius, so nothing inside ever touches a corner.
    _CARD_RADIUS = 10
    _CARD_TILE = 320            # source image size (px): see _setup_cards
    _card_generation = 0

    def _setup_cards(self, style):
        if not HAS_PIL:
            return
        App._card_generation += 1
        gen = App._card_generation
        r = self._CARD_RADIUS
        for tag, backdrop in (('Card', BG), ('CardP', PANEL), ('CardW', BG_WELL)):
            # The middle of a 9-slice image is repainted by TILING it, so a small image makes a tall card (the Keybinds list is
            # thousands of pixels high) cost hundreds of thousands of tile draws per repaint: that froze the Settings tab for
            # 40 s. A large flat centre makes it a handful of draws.
            img = _button_asset_image((self._CARD_TILE, self._CARD_TILE), r, PANEL, '#2b333b', backdrop, 1)
            photo = ImageTk.PhotoImage(img)
            _UI_IMAGE_REFS.append(photo)
            style.element_create(f'{tag}{gen}.bd', 'image', photo, border=r, sticky='nsew')
            style.layout(f'{tag}.TFrame', [(f'{tag}{gen}.bd', {'sticky': 'nswe'})])

    def _card(self, parent, title=None, nested=False, pack=False, pad=(10, 8), **pk):
        """A rounded panel. Returns its body (a tk.Frame to build into); the panel itself is body.outer, which is what
        gets packed or gridded (pass pack=True to have it packed full width). With a title, an accent heading sits at the top."""
        if HAS_PIL:
            outer = ttk.Frame(parent, style=('CardP.TFrame' if nested else 'Card.TFrame'))
        else:
            outer = tk.Frame(parent, bg=PANEL, highlightthickness=1, highlightbackground='#2e2e2e')
        body = tk.Frame(outer, bg=PANEL)
        body.pack(fill='both', expand=True, padx=pad[0], pady=pad[1])
        body.outer = outer
        if title:
            tk.Label(body, text=title, bg=PANEL, fg=ACCENT, font=(FF, 10, 'bold'), anchor='w').pack(fill='x', pady=(0, 3))
        if pack:
            opts = dict(fill='x', padx=8, pady=6)
            opts.update(pk)
            outer.pack(**opts)
        return body

    # A ttk 9-slice image element's `border` sets a hard MINIMUM button
    # size along each axis (measured: height = 31 + 2*border, regardless
    # of font/padding) — the original border=10 was quietly inflating
    # every button from ~35px to ~51px tall, which broke the footer's
    # tight fixed-height layout (the transpose combobox below About/Stop
    # tone got squeezed and overlapped). border=3 keeps that inflation
    # down to ~2px (visually unnoticeable) while still showing a clearly
    # rounded corner.
    _ROUND_BTN_IMG_SIZE = 24   # source image size (px) before ttk stretches it
    _ROUND_BTN_RADIUS   = 4    # corner radius (px) — "slight," not pill-shaped
    _ROUND_BTN_BORDER   = 3    # 9-slice inset ttk keeps fixed while stretching the middle

    _round_btn_generation = 0   # bumped each call so re-running after a theme change gets fresh element names

    def _setup_rounded_buttons(self, style):
        """Give every ttk.Button a slight border radius. Tk's button
        rendering is fundamentally rectangular — there is no CSS-style
        border-radius property to set — so this works around it the
        standard Tk way: draw the rounded shape once per visual state as
        a small image, then hand it to ttk as a 9-slice ('border=')
        image element, which Tk stretches to fit any button's actual
        width/height while keeping the rounded corners intact. Redefining
        the base 'TButton'/'Go.TButton' layouts here (rather than adding
        a new style name) means every existing ttk.Button call site
        picks this up automatically, with nothing to change per-site.

        Each button asset is composited onto an OPAQUE PANEL-colored
        backdrop (_button_asset_image) rather than left transparent — an
        earlier transparent version showed a stray light/dark fringe at
        the corners and edges in testing, since ttk's image style element
        doesn't composite a transparent PNG's edges the way a Canvas
        does. Baking the real backdrop color in sidesteps that entirely:
        there's no transparent pixel left for anything to render wrong.

        Raw tk.Button widgets (a handful of places that need dynamic
        per-instance colors — REC/ARM, the IR A/B slot buttons, the
        pitch-pipe note buttons) are a different widget class entirely
        and don't go through ttk styles at all, so they're unaffected by
        this and stay square.

        Re-runnable: App._apply_theme() calls this again after the user
        changes the accent/background color, so element names carry a
        generation suffix — ttk errors on redefining an existing element
        name, and there's no public "delete element" call to undo the
        old one first.

        Silently skipped if Pillow isn't installed — buttons stay their
        normal square selves; nothing else about the app depends on it.
        """
        if not HAS_PIL:
            return
        size, radius, border = (self._ROUND_BTN_IMG_SIZE, self._ROUND_BTN_RADIUS,
                                 self._ROUND_BTN_BORDER)
        App._round_btn_generation += 1
        gen = App._round_btn_generation

        def asset(fill, outline):
            img = _button_asset_image((size, size), radius, fill, outline, PANEL, 1)
            photo = ImageTk.PhotoImage(img)
            _UI_IMAGE_REFS.append(photo)
            return photo

        # Plain buttons: dark slate with a soft top-to-bottom gradient, the same family as the small buttons in the top
        # bar; the outline turns to the accent on hover and the face sinks on press.
        def grad(top, bottom, outline):
            photo = ImageTk.PhotoImage(_gradient_button_image((size, size), radius, top, bottom, outline, PANEL))
            _UI_IMAGE_REFS.append(photo)
            return photo
        edge = '#3a4650'
        normal   = grad('#2c353d', '#262e35', edge)
        hover    = grad('#35404a', '#2d373f', _scale_color(ACCENT, 0.85))
        pressed  = grad('#1e242a', '#242c33', ACCENT)
        disabled = grad('#202428', '#1c1f23', '#2a2f34')

        style.element_create(f'Rounded{gen}.button', 'image', normal,
                              ('disabled', disabled),
                              ('pressed', pressed),
                              ('active', hover),
                              border=border, sticky='nsew')
        style.layout('TButton', [
            (f'Rounded{gen}.button', {'sticky': 'nswe', 'children': [
                ('Button.focus', {'sticky': 'nswe', 'children': [
                    ('Button.padding', {'sticky': 'nswe', 'children': [
                        ('Button.label', {'sticky': 'nswe'})]})]})]})])
        style.configure('TButton', foreground=FG)
        style.map('TButton', foreground=[('disabled', '#6b747c'), ('active', '#ffffff')])

        # Go.TButton (Start Amp / Start Tuner) — the one "primary action"
        # style already gets its own name in the code, so it's a natural
        # place to put the accent color front and center instead of
        # leaving it the same neutral grey as every other button. Hover/
        # pressed/outline shades are derived from the current ACCENT
        # rather than hand-picked, so any accent color the user chooses
        # gets sensible-looking button states for free.
        go_outline = _scale_color(ACCENT, 0.55)
        go_normal  = grad(_lighten_color(ACCENT, 8), _scale_color(ACCENT, 0.93), go_outline)
        go_hover   = grad(_lighten_color(ACCENT, 22), _lighten_color(ACCENT, 6), go_outline)
        go_pressed = grad(_scale_color(ACCENT, 0.78), _scale_color(ACCENT, 0.85), _scale_color(ACCENT, 0.4))
        style.element_create(f'RoundedGo{gen}.button', 'image', go_normal,
                              ('disabled', disabled),
                              ('pressed', go_pressed),
                              ('active', go_hover),
                              border=border, sticky='nsew')
        style.layout('Go.TButton', [
            (f'RoundedGo{gen}.button', {'sticky': 'nswe', 'children': [
                ('Button.focus', {'sticky': 'nswe', 'children': [
                    ('Button.padding', {'sticky': 'nswe', 'children': [
                        ('Button.label', {'sticky': 'nswe'})]})]})]})])
        style.map('Go.TButton',
                  foreground=[('disabled', DIM), ('!disabled', FG)])

    # ── top-level layout ─────────────────────────────────────

    TAB_RIG, TAB_PLAY, TAB_LIBRARY, TAB_SETTINGS = 0, 1, 2, 3

    def report_callback_exception(self, exc, val, tb):
        """Tk calls this for an error inside any button, key or timer callback. Log it, then do what Tk would have done."""
        _log_error('Tk callback', exc, val, tb)
        traceback.print_exception(exc, val, tb)

    def _build(self):
        # Optional Tank-G section: only exists when the tankg-bridge add-on folder is present.
        if getattr(self, '_tankg', None) is None:
            self._tankg = _load_tankg_api()
        if getattr(self, '_ms50g', None) is None:
            self._ms50g = _load_ms50g_export()
        # ── persistent tuner footer, and the top bar (amp, profile) ──
        self._build_statusbar()
        self._build_footer()
        self._build_topbar()

        # ── four tabs: the whole rig on one screen; practice tools; the profile library; settings ──
        nb = ttk.Notebook(self)
        self._notebook = nb   # kept so _full_rebuild_ui() can restore the selected tab
        nb.pack(fill='both', expand=True, padx=8, pady=(3, 0))
        nb.bind('<<NotebookTabChanged>>', lambda e: _trail('tab -> ' + str(nb.tab(nb.select(), 'text')).strip()))
        t_rig, t_play, t_lib, t_settings = (ttk.Frame(nb) for _ in range(4))
        nb.add(t_rig,      text='  Rig  ')
        nb.add(t_play,     text='  Play  ')
        nb.add(t_lib,      text='  Library  ')
        nb.add(t_settings, text='  Settings  ')

        self._pedals_tab_root = t_rig  # kept to allow rebuilding after a profile load
        self._tab_pedals(t_rig)
        self._tab_play(t_play)
        self._tab_library(t_lib)
        self._tab_settings(t_settings)

        # Global keybind dispatch — single <KeyPress>/<KeyRelease> binds
        # rather than per-widget or per-key, since mappings are entirely
        # user-configurable on the Settings tab (Learn mode) and looked up
        # by keysym at dispatch time rather than baked into the bind
        # itself. See _on_key_press/_on_key_release.
        self.bind_all('<Control-s>', lambda e: self._quick_save())
        self.bind_all('<Control-o>', lambda e: self._quick_open())
        self.bind_all('<KeyPress>', self._on_key_press)
        self.bind_all('<KeyRelease>', self._on_key_release)

    def _build_topbar(self):
        """Always visible, whichever tab is open: start / stop the amp, and the current profile with quick access to the
        Library and to Load / Save."""
        bar = tk.Frame(self, bg=BG)
        bar.pack(side='top', fill='x', padx=10, pady=(8, 2))
        self.amp_btn = ttk.Button(bar, text='▶  START AMP', style='Go.TButton', command=self._toggle_amp)
        self.amp_btn.pack(side='left', ipadx=14)
        self.amp_stat = tk.Label(bar, text='Stopped', bg=BG, fg=DIM, font=(FF, 11))
        self.amp_stat.pack(side='left', padx=(12, 16))
        pill = self._card(bar, None, pad=(14, 7))
        # (packed last, below: the scene and live cards claim their width first, so on a narrow window it is the
        # profile name that gives way, never the buttons)
        cap = tk.Label(pill, text='PROFILE', bg=PANEL, fg=DIM, font=(FF, 8, 'bold'))
        cap.pack(side='left', padx=(0, 10))

        def _cap_fit(e, cap=cap):
            # on a narrow card the caption goes, so the profile's name keeps a readable width
            narrow = e.width < 600
            if narrow and cap.winfo_manager():
                cap.pack_forget()
            elif not narrow and not cap.winfo_manager():
                cap.pack(side='left', padx=(0, 10), before=pill.pack_slaves()[0] if pill.pack_slaves() else None)
        pill.bind('<Configure>', _cap_fit, add='+')
        for text, cmd in (('Save…', lambda: self._quick_save()), ('Load…', lambda: self._load_profile()),
                          ('Library', lambda: self._library_show_current())):
            self._mini_btn(pill, text, cmd).pack(side='right', padx=(4, 0))
        recent = self._mini_btn(pill, 'Recent ▾', lambda: self._recent_menu(), width_px=76)
        recent.pack(side='right', padx=(4, 0))
        self._tip(recent, 'Your last 10 profiles')
        new_b = self._mini_btn(pill, 'New', lambda: self._new_profile(), width_px=40)
        new_b.pack(side='right', padx=(4, 0))
        self._tip(new_b, 'Start a blank profile: no capture or IRs, every pedal off, EQ flat')
        # small arrow: drops the profile's description below the bar (a tooltip-style panel)
        self._desc_pill, self._desc_open = pill, False
        self.desc_arrow = tk.Label(pill, text='▾', bg=PANEL, fg=DIM, font=(FF, 11), cursor='hand2', padx=4)
        self.desc_arrow.pack(side='right', padx=(0, 2))
        self.desc_arrow.bind('<Button-1>', lambda e: self._desc_toggle())
        self.desc_arrow.bind('<Enter>', lambda e: self.desc_arrow.configure(fg=FG))
        self.desc_arrow.bind('<Leave>', lambda e: self.desc_arrow.configure(fg=ACCENT if self._desc_open else DIM))
        self.profile_lbl = tk.Label(pill, text='No profile loaded', bg=PANEL, fg=DIM, font=(FF, 11, 'bold'), anchor='w')
        self.profile_lbl.pack(side='left', fill='x', expand=True)
        scn = self._card(bar, None, pad=(12, 7))
        tk.Label(scn, text='SCENE', bg=PANEL, fg=DIM, font=(FF, 8, 'bold')).pack(side='left', padx=(0, 8))
        self._scene_btns = []
        for i in range(SCENE_COUNT):
            b = tk.Label(scn, text=SCENE_LETTERS[i], bd=0, cursor='hand2', compound='center', font=(FF, 10, 'bold'),
                         bg=PANEL, fg=FG, padx=0 if HAS_PIL else 9, pady=0 if HAS_PIL else 2)
            b.pack(side='left', padx=(0, 4))
            b.bind('<Button-1>', lambda e, i=i: self._scene_select(i))
            b.bind('<Button-3>', lambda e, i=i: self._scene_menu(e, i))
            self._tip(b, lambda i=i: f'Scene {SCENE_LETTERS[i]}: switch to it (right-click for more)')
            self._scene_btns.append(b)
        self._scene_imgs = {}
        self._scene_refresh_ui()
        # Tank-G live mode: only on a build that has the tankg-bridge add-on next to it
        self.live_btn = self.live_lbl = None
        if getattr(self, '_tankg', None) is not None:
            lv = self._card(bar, None, pad=(12, 7))
            lv.outer.pack(side='right', padx=(8, 0))
            self.tg_title = tk.Label(lv, text='TANK-G', bg=PANEL, fg=DIM, font=(FF, 8, 'bold'))
            self.tg_title.pack(side='left', padx=(0, 8))

            self.live_btn = self._mini_btn(lv, 'Go live', self._live_toggle, width_px=84)
            self.live_btn.pack(side='left')
            self._tip(self.live_btn, lambda: 'Tank-G not detected' if str(self.live_btn.cget('state')) == 'disabled' else 'Play this rig on the pedal')
            self.after(600, self._tg_title_poll)
            # the studio "on air" light: dark when off, amber while sending, red when live
            self.live_light = tk.Canvas(lv, width=18, height=18, bg=PANEL, highlightthickness=0, bd=0)
            self.live_light.pack(side='left', padx=(8, 0))
            self._live_bulb = self.live_light.create_oval(3, 3, 15, 15, fill='#3a2024', outline='#1c1012', width=1)
            self._live_glow = self.live_light.create_oval(0, 0, 18, 18, outline='', fill='')
            self.live_lbl = tk.Label(lv, text='', bg=PANEL, fg=DIM, font=(FF, 9), width=12, anchor='w')
            self.live_lbl.pack(side='left', padx=(8, 0))
            self._live_pct = 0.0
            self.live_bar = tk.Canvas(lv, width=86, height=10, bg='#0e0e0e', highlightthickness=1, highlightbackground='#2c333b')
            # tuning fork: puts the pedal into its own tuner (output muted) and back
            self._tuner_on = False
            self.fork = tk.Canvas(lv, width=26, height=26, bg=PANEL, highlightthickness=0, bd=0, cursor='hand2')
            self.fork.pack(side='left', padx=(4, 0))
            self.fork.bind('<Button-1>', lambda e: self._tuner_toggle())
            self._tip(self.fork, 'Tuner on the Tank-G pedal')
            self.fork.bind('<Enter>', lambda e: self._fork_paint(hover=True))
            self.fork.bind('<Leave>', lambda e: self._fork_paint())
            self._fork_paint()
            self._live_paint()
            if not getattr(self, '_live_polling', False):
                self._live_polling = True
                self.after(200, self._live_tick)
        scn.outer.pack(side='right', padx=(8, 0))
        pill.outer.pack(side='left', fill='x', expand=True)

    def _desc_text(self):
        try:
            t = self.profile_notes.get('1.0', 'end-1c').strip()
        except (tk.TclError, AttributeError):
            t = ''
        return (t[:1500] + ('…' if len(t) > 1500 else '')) if t else 'No description saved with this profile. Write one in the Rig tab (profile notes), then Save.'

    def _desc_toggle(self, force=None):
        want = (not self._desc_open) if force is None else force
        box = getattr(self, '_desc_box', None)
        if not want:
            if box is not None:
                box.place_forget()
            self._desc_open = False
            self.desc_arrow.configure(text='▾', fg=DIM)
            return
        if box is None:
            box = self._desc_box = tk.Frame(self, bg=PANEL, highlightthickness=1, highlightbackground=ACCENT)
            self._desc_name = tk.Label(box, bg=PANEL, fg=ACCENT, font=(FF, 9, 'bold'), anchor='w')
            self._desc_name.pack(fill='x', padx=12, pady=(8, 2))
            self._desc_lbl = tk.Label(box, bg=PANEL, fg=FG, font=(FF, 10), anchor='nw', justify='left', wraplength=520)
            self._desc_lbl.pack(fill='x', padx=12, pady=(0, 10))
            self.bind('<Escape>', lambda e: self._desc_toggle(False), add='+')
            self.bind('<Button-1>', lambda e: self._desc_click_away(e), add='+')
        self._desc_refresh()
        self._desc_open = True
        self.desc_arrow.configure(text='▴', fg=ACCENT)
        self.update_idletasks()
        pill = self._desc_pill.outer
        x = max(0, pill.winfo_rootx() - self.winfo_rootx())
        y = pill.winfo_rooty() - self.winfo_rooty() + pill.winfo_height() + 2
        box.place(x=x, y=y)
        box.lift()

    def _desc_refresh(self):
        self._desc_name.configure(text=self.profile_lbl.cget('text'))
        self._desc_lbl.configure(text=self._desc_text())

    def _desc_click_away(self, e):
        if not self._desc_open:
            return
        w = e.widget
        while w is not None:
            if w is self._desc_box or w is self.desc_arrow:
                return
            w = getattr(w, 'master', None)
        self._desc_toggle(False)

    def _set_profile_label(self, name):
        self.profile_lbl.configure(text=name, fg=FG)
        if getattr(self, '_desc_open', False):
            self.after(50, self._desc_refresh)
        lib = getattr(self, '_lib_cur_card', None)
        if lib is not None:
            try:
                lib.configure(text=f'Current profile  ·  {name}')
            except tk.TclError:
                pass
        if hasattr(self, '_lib_tree'):
            self._library_refresh(keep=True)

    # ── pill buttons (a segmented control) ───────────────────

    def _pill_bar(self, parent, items, command, selected=None):
        """Rounded pill buttons, one selected at a time. items: [(key, label)]. Returns (bar, select(key))."""
        bar = tk.Frame(parent, bg=BG)
        font = (FF, 10, 'bold')
        btns, imgs = {}, {}
        state = {'sel': None}
        h = 28

        def img(w, fill, outline):
            if not HAS_PIL:
                return None
            ph = ImageTk.PhotoImage(_button_asset_image((w, h), h // 2, fill, outline, BG, 1))
            _UI_IMAGE_REFS.append(ph)
            return ph

        def paint(key):
            on = state['sel'] == key
            lbl = btns[key]
            lbl.configure(fg=(ACCENT_DARK if on else FG), bg=(ACCENT if on else BG) if not HAS_PIL else BG)
            if HAS_PIL:
                lbl.configure(image=imgs[key]['on' if on else 'off'])

        def select(key, notify=True):
            state['sel'] = key
            for k in btns:
                paint(k)
            if notify and command:
                command(key)

        for key, text in items:
            try:
                w = self._text_width(font, text) + 34
            except tk.TclError:
                w = 104
            lbl = tk.Label(bar, text=text, font=font, bd=0, cursor='hand2', compound='center', bg=BG, fg=FG,
                           padx=0 if HAS_PIL else 14, pady=0 if HAS_PIL else 3)
            imgs[key] = dict(on=img(w, ACCENT, _scale_color(ACCENT, 0.6)), off=img(w, PANEL, '#33404a'),
                             hover=img(w, _lighten_color(PANEL, 14), '#4a5a66'))
            if HAS_PIL:
                lbl.configure(width=w, height=h)
            lbl.pack(side='left', padx=(0, 6))
            lbl.bind('<Button-1>', lambda e, k=key: select(k))
            if HAS_PIL:
                lbl.bind('<Enter>', lambda e, k=key: btns[k].configure(image=imgs[k]['hover']) if state['sel'] != k else None)
                lbl.bind('<Leave>', lambda e, k=key: paint(k))
            btns[key] = lbl
        select(selected or items[0][0], notify=False)
        return bar, select

    def _stacked_pages(self, root, items, attr, extra_top=None, lazy=None):
        """A pill bar over a stack of pages (each page a frame the caller builds into). Returns {key: frame}."""
        top = tk.Frame(root, bg=BG)
        top.pack(fill='x', padx=10, pady=(8, 4))
        host = tk.Frame(root, bg=BG)
        host.pack(fill='both', expand=True)
        host.grid_rowconfigure(0, weight=1)
        host.grid_columnconfigure(0, weight=1)
        pages = {}
        for key, _txt in items:
            f = ttk.Frame(host)
            f.grid(row=0, column=0, sticky='nsew')
            pages[key] = f
        last = getattr(self, attr, None)
        sel = last if last in pages else items[0][0]

        def show(key):
            _trail(f'pill {attr} -> {key}')
            setattr(self, attr, key)
            if lazy and key in lazy:
                build = lazy.pop(key)                    # a long page: built the first time it is opened
                try:
                    build()
                except Exception:
                    _trail(f'lazy page {key} failed')
            pages[key].tkraise()
        bar, select = self._pill_bar(top, items, show, selected=sel)
        bar.pack(side='left')
        show(sel)
        self._pill_selectors = getattr(self, '_pill_selectors', {})
        self._pill_selectors[attr] = select
        return pages

    def _tab_play(self, root):
        """The practice tools, one pill each: Looper, Record, Metronome."""
        pages = self._stacked_pages(root, [('looper', 'Looper'), ('record', 'Record'), ('metro', 'Metronome')], '_play_sel')
        self._tab_looper(pages['looper'])
        self._tab_record(pages['record'])
        self._tab_metro(pages['metro'])

    # ── Library: browse and load Tone Profiles ───────────────

    def _tab_library(self, root):
        root.grid_columnconfigure(0, weight=5, minsize=300)
        root.grid_columnconfigure(1, weight=6, minsize=380)
        root.grid_rowconfigure(0, weight=1)
        left = tk.Frame(root, bg=BG)
        left.grid(row=0, column=0, sticky='nsew', padx=(10, 5), pady=8)
        right = tk.Frame(root, bg=BG)
        right.grid(row=0, column=1, sticky='nsew', padx=(5, 10), pady=8)

        # the list: search, then the profiles grouped by folder
        lc = self._card(left, None, pad=(10, 10))
        lc.outer.pack(fill='both', expand=True)
        top = tk.Frame(lc, bg=PANEL)
        top.pack(fill='x', pady=(0, 6))
        self.lib_search_var = tk.StringVar()
        ent = tk.Entry(top, textvariable=self.lib_search_var, bg=BG_WELL, fg=FG, insertbackground=FG, relief='flat',
                       font=(FF, 11), highlightthickness=1, highlightbackground='#2c333b', highlightcolor=ACCENT)
        ent.pack(side='left', fill='x', expand=True, ipady=5)
        self._lib_search_entry = ent
        # a hint inside the empty search box (cleared on focus; the filter ignores it)
        ph = 'Search profiles…'
        self._lib_ph_text = ph
        self._lib_ph = True
        ent.insert(0, ph)
        ent.configure(fg=DIM)

        def _focus_in(_e):
            if self._lib_ph:
                self._lib_ph = False
                ent.delete(0, 'end')
                ent.configure(fg=FG)

        def _focus_out(_e):
            if not ent.get():
                self._lib_ph = True
                ent.insert(0, ph)
                ent.configure(fg=DIM)
        ent.bind('<FocusIn>', _focus_in)
        ent.bind('<FocusOut>', _focus_out)
        self._mini_btn(top, 'Refresh', lambda: self._library_refresh(keep=True)).pack(side='left', padx=(6, 0))
        self._mini_btn(top, 'Folder', self._library_open_folder).pack(side='left', padx=(4, 0))
        self.lib_search_var.trace_add('write', lambda *_a: self._library_refresh(keep=True))
        tw = tk.Frame(lc, bg=PANEL)
        tw.pack(fill='both', expand=True)
        self._lib_tree = ttk.Treeview(tw, show='tree', selectmode='browse')
        vsb = ttk.Scrollbar(tw, orient='vertical', command=self._lib_tree.yview)
        self._lib_tree.configure(yscrollcommand=vsb.set)
        vsb.pack(side='right', fill='y')
        self._lib_tree.pack(side='left', fill='both', expand=True)
        self._lib_tree.tag_configure('current', foreground=ACCENT)
        self._lib_tree.bind('<<TreeviewSelect>>', lambda e: self._library_select())
        self._lib_tree.bind('<Double-1>', lambda e: self._library_load())
        self._lib_tree.bind('<Return>', lambda e: self._library_load())
        self._lib_count = tk.Label(lc, text='', bg=PANEL, fg=DIM, font=(FF, 9), anchor='w')
        self._lib_count.pack(fill='x', pady=(6, 0))

        # the selected profile: what it is, and the load button
        sc = self._card(right, None, pad=(14, 12))
        sc.outer.pack(fill='x')
        self._lib_name = tk.Label(sc, text='Pick a profile', bg=PANEL, fg=FG, font=(FF, 14, 'bold'), anchor='w',
                                  wraplength=520, justify='left')
        self._lib_name.pack(fill='x')
        self._lib_meta = tk.Label(sc, text='Double-click a profile in the list, or select it and press Load.',
                                  bg=PANEL, fg=DIM, font=(FF, 9), anchor='w', wraplength=520, justify='left')
        self._lib_meta.pack(fill='x', pady=(2, 6))
        self._lib_notes = tk.Text(sc, height=6, wrap='word', bg=BG_WELL, fg=FG, relief='flat', font=(FF, 10), padx=8, pady=6,
                                  highlightthickness=1, highlightbackground='#2c333b', state='disabled')
        self._lib_notes.pack(fill='x')
        self._lib_scene_box = tk.Frame(sc, bg=PANEL)        # the selected profile's scenes, drawn by _lib_scenes_render
        self._lib_scene_box.pack(fill='x', pady=(8, 0))
        brow = tk.Frame(sc, bg=PANEL)
        brow.pack(fill='x', pady=(8, 0))
        self.lib_load_btn = ttk.Button(brow, text='Load profile', style='Go.TButton', command=self._library_load)
        self.lib_load_btn.pack(side='left')
        ttk.Button(brow, text='Load from file…', command=self._load_profile).pack(side='left', padx=8)
        # Only with the optional ms50g-bridge folder next to the app (see _load_ms50g_export).
        if getattr(self, '_ms50g', None) is not None:
            ms_btn = ttk.Button(brow, text='Export to MS-50G…', command=self._lib_ms50g_export)
            ms_btn.pack(side='left')
            ms_send = ttk.Button(brow, text='Send to MS-50G patch…', command=self._ms50g_send_dialog)
            ms_send.pack(side='left', padx=(8, 0))
            ms_mng = ttk.Button(brow, text='Manage MS-50G…', command=self._ms50g_manage_dialog)
            ms_mng.pack(side='left', padx=(8, 0))
            self._tip(ms_mng, "See the amps and cabs SoloTone put on the MS-50G, remove them, or clear a patch")
            self._tip(ms_send, "Send a NAM and up to two cab IRs to a patch on a Zoom MS-50G over USB (asks before overwriting)")
            self._tip(ms_btn, "Write this profile's amp and cab as Zoom .ZDL effect files for the original MS-50G / MS-60B / MS-70CDR")
        # Only on a build that has the optional tankg-bridge add-on next to it (see _load_tankg_api); without it the button
        # is not there at all.
        self.lib_tg_btn = self.lib_tg_lbl = self.lib_copy_btn = self.lib_slot_btn = None
        if getattr(self, '_tankg', None) is not None:
            ok, why = self._tankg.available()
            trow = tk.Frame(sc, bg=PANEL)
            def _tg_place(_e=None, trow=trow, brow=brow, sc=sc):
                """Tank-G controls ride on the Load line when there is room, else wrap to their own line."""
                try:
                    used = sum(c.winfo_reqwidth() for c in brow.winfo_children() if c is not trow) + 24
                    room = brow.winfo_width() >= used + trow.winfo_reqwidth() + 16
                    want = 'in' if room else 'below'
                    if getattr(trow, '_where', None) == want:
                        return
                    trow._where = want
                    trow.pack_forget()
                    if room:
                        trow.pack(in_=brow, side='left', padx=(16, 0))
                    else:
                        trow.pack(in_=sc, fill='x', pady=(8, 0), after=brow)
                except tk.TclError:
                    pass
            brow.bind('<Configure>', _tg_place)
            self.after_idle(_tg_place)
            tk.Label(trow, text='TANK-G', bg=PANEL, fg=DIM, font=(FF, 8, 'bold')).pack(side='left', padx=(0, 10))
            self.lib_tg_btn = self._mini_btn(trow, 'Load Live', self._library_go_live, width_px=112)
            self.lib_tg_btn.pack(side='left')
            self.lib_copy_btn = self._mini_btn(trow, 'Load Tank-G >', self._lib_tg_copy, width_px=112)
            self.lib_copy_btn.pack(side='left', padx=(8, 0))
            self._tip(self.lib_copy_btn, 'Copy this profile into the preset slot chosen on the right (the pedal asks you to confirm)')
            self._lib_slot = 0
            self.lib_slot_btn = self._mini_btn(trow, 'Slot 1A ▾', None, width_px=112)
            self.lib_slot_btn.pack(side='left', padx=8)
            self.lib_slot_btn.bind('<Button-1>', lambda e: self._lib_slot_menu())
            self._tip(self.lib_slot_btn, "Which of the pedal's 32 presets (1A to 8D) to copy this profile into")
            if not ok:
                for b_ in (self.lib_tg_btn, self.lib_copy_btn):
                    b_.configure(state='disabled')
            self.lib_tg_lbl = tk.Label(sc, text='' if ok else f'Tank-G: {why}', bg=PANEL, fg=DIM, font=(FF, 9), anchor='w',
                                       wraplength=520, justify='left')
            self.lib_tg_lbl.pack(fill='x', pady=(6, 0))

        # the current profile: its notes (saved with it) and Save
        cc = self._card(right, None, pad=(14, 12))
        cc.outer.pack(fill='both', expand=True, pady=(10, 0))
        self._lib_cur_card = tk.Label(cc, text='Current profile', bg=PANEL, fg=ACCENT, font=(FF, 10, 'bold'), anchor='w')
        self._lib_cur_card.pack(fill='x')
        tk.Label(cc, text='Notes  (saved with the profile: pickup, guitar knobs, tips)', bg=PANEL, fg=DIM,
                 font=(FF, 9), anchor='w').pack(fill='x', pady=(2, 2))
        nrow = tk.Frame(cc, bg=PANEL)
        nrow.pack(fill='both', expand=True)
        self.profile_notes = tk.Text(nrow, height=5, wrap='word', bg=BG_WELL, fg=FG, insertbackground=FG, relief='flat',
                                     font=(FF, 10), padx=8, pady=6, highlightthickness=1, highlightbackground='#2c333b',
                                     highlightcolor=ACCENT, undo=True)
        nsb = ttk.Scrollbar(nrow, orient='vertical', command=self.profile_notes.yview)
        self.profile_notes.configure(yscrollcommand=nsb.set)
        nsb.pack(side='right', fill='y')
        self.profile_notes.pack(side='left', fill='both', expand=True)
        srow = tk.Frame(cc, bg=PANEL)
        srow.pack(fill='x', pady=(8, 0))
        ttk.Button(srow, text='Save profile…', command=self._save_profile).pack(side='left')
        tk.Label(srow, text=f'.{PROFILE_EXT.lstrip(".")}: the NAM and IR files, every pedal, EQ, gains, tuning',
                 bg=PANEL, fg=DIM, font=(FF, 9)).pack(side='left', padx=10)
        self._lib_items = {}
        self._lib_sel = None
        self._library_refresh()

    def _library_scan(self):
        """[(folder, name, path)] for every Tone Profile under the profiles folder."""
        out = []
        try:
            for f in PROFILE_DIR.rglob('*' + PROFILE_EXT):
                rel = f.relative_to(PROFILE_DIR)
                out.append((str(rel.parent) if str(rel.parent) != '.' else '', f.stem, str(f)))
        except OSError:
            pass
        return sorted(out, key=lambda t: (t[0].lower(), t[1].lower()))

    def _library_refresh(self, keep=False):
        tree = getattr(self, '_lib_tree', None)
        if tree is None:
            return
        try:
            tree.winfo_exists()
        except tk.TclError:
            return
        sel_path = self._lib_sel if keep else None
        terms = [] if getattr(self, '_lib_ph', False) else self.lib_search_var.get().lower().split()
        tree.delete(*tree.get_children())
        self._lib_items = {}
        rows = self._library_scan()
        cur = getattr(self, '_current_profile_path', None)
        shown, groups, node = 0, {}, {}
        for folder, name, path in rows:
            hay = (folder + ' ' + name).lower()
            if not all(t in hay for t in terms):
                continue
            same = cur and os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(cur))
            if folder not in groups:
                groups[folder] = tree.insert('', 'end', text=(folder.replace('\\', ' / ') or 'Profiles'),
                                             open=bool(terms) or len(set(r[0] for r in rows)) <= 3)
            if same:
                tree.item(groups[folder], open=True)                  # the current profile's folder is always open
            iid = tree.insert(groups[folder], 'end', text='  ' + name, tags=(('current',) if same else ()))
            self._lib_items[iid] = path
            node[path] = iid
            shown += 1
        self._lib_count.configure(text=(f'{shown} of {len(rows)} profiles' if terms else f'{len(rows)} profiles')
                                  + f'  ·  {PROFILE_DIR}')
        if sel_path in node:
            tree.selection_set(node[sel_path])
            tree.focus(node[sel_path])
            tree.see(node[sel_path])

    def _library_show_current(self):
        """The Library button in the top bar: open the Library tab with the loaded profile found, selected and in view
        (its folder opened, and any search filter that would hide it cleared)."""
        self._notebook.select(self.TAB_LIBRARY)
        cur = getattr(self, '_current_profile_path', None)
        if not cur:
            return
        ent = getattr(self, '_lib_search_entry', None)
        if ent is not None and not self._lib_ph and self.lib_search_var.get().strip():
            self._lib_ph = True
            ent.delete(0, 'end')
            ent.insert(0, self._lib_ph_text)
            ent.configure(fg=DIM)
        self._lib_sel = cur
        self._library_refresh(keep=True)
        self.after_idle(lambda: self._lib_tree.see(self._lib_tree.selection()[0]) if self._lib_tree.selection() else None)

    def _library_open_folder(self):
        try:
            PROFILE_DIR.mkdir(exist_ok=True)
            if sys.platform.startswith('win'):
                os.startfile(str(PROFILE_DIR))
            else:
                import subprocess
                subprocess.Popen(['open' if sys.platform == 'darwin' else 'xdg-open', str(PROFILE_DIR)])
        except Exception as e:
            messagebox.showerror('Open folder', str(e))

    def _library_select(self):
        _trail('library select')
        sel = self._lib_tree.selection()
        path = self._lib_items.get(sel[0]) if sel else None
        self._lib_sel = path
        notes = ''
        if path is None:
            self._lib_name.configure(text='Pick a profile')
            self._lib_meta.configure(text='Double-click a profile in the list, or select it and press Load.')
        else:
            try:
                data = json.loads(pathlib.Path(path).read_text(encoding='utf-8'))
            except Exception as e:
                data = {}
                notes = f'Could not read this file: {e}'
            self._lib_name.configure(text=data.get('name') or pathlib.Path(path).stem)
            nam = pathlib.Path(data['nam_path']).stem if data.get('nam_path') else 'no NAM model'
            irs = [x for x in (data.get('ir_paths') or []) if x]
            on = sum(1 for k, v in (data.get('pedals') or {}).items() if k.endswith('_on') and v is True)
            self._lib_meta.configure(text=f'{nam}  ·  {len(irs)} cab IR{"s" if len(irs) != 1 else ""}  ·  {on} pedal{"s" if on != 1 else ""} on'
                                          f'  ·  {data.get("tuning", "")}')
            notes = data.get('notes') or notes
        self._lib_notes.configure(state='normal')
        self._lib_notes.delete('1.0', 'end')
        self._lib_notes.insert('1.0', notes or '(no notes)')
        self._lib_notes.configure(state='disabled')
        self._lib_scenes_render(data if path is not None else None)

    def _lib_scenes_render(self, data):
        """The selected profile's four scenes as small boards: the pedals in chain order, lit when they are on in that scene,
        washed out when off (the same icons as the Rig tab), with the scene's name and what it does to the input level."""
        box = self._lib_scene_box
        for c in box.winfo_children():
            c.destroy()
        if not data:
            return
        pedals = data.get('pedals') or {}
        codes = [c for c in (pedals.get('order') or []) if c in PEDAL_ICON_SPECS] or list(PEDAL_ICON_SPECS)
        blk = data.get('scenes') if isinstance(data.get('scenes'), dict) else {}
        slots = list(blk.get('slots') or [])[:SCENE_COUNT]
        slots += [None] * (SCENE_COUNT - len(slots))
        names = list(blk.get('names') or [''] * SCENE_COUNT)
        active = blk.get('active') if isinstance(blk.get('active'), int) else 0
        has = any(isinstance(x, dict) for x in slots)
        if not has:                       # a profile from before scenes: its own settings are scene A
            slots[0] = {'pedals': pedals, 'in_gain': data.get('in_gain', 1.0)}
            active = 0
        head = tk.Frame(box, bg=PANEL)
        head.pack(fill='x', pady=(0, 4))
        tk.Label(head, text='SCENES', bg=PANEL, fg=DIM, font=(FF, 8, 'bold')).pack(side='left')
        tk.Label(head, text=('opens on ' + SCENE_LETTERS[active] if has else 'none saved: this profile opens as scene A'),
                 bg=PANEL, fg=DIM, font=(FF, 9)).pack(side='left', padx=8)
        grid = tk.Frame(box, bg=PANEL)
        grid.pack(fill='x')
        for col in range(2):
            grid.grid_columnconfigure(col, weight=1, uniform='scene')
            grid.grid_rowconfigure(col, weight=1, uniform='scenerow')
        for i in range(SCENE_COUNT):
            snap = slots[i] if isinstance(slots[i], dict) and isinstance(slots[i].get('pedals'), dict) else None
            live = has and i == active
            card = tk.Frame(grid, bg=BG_WELL, highlightthickness=1, highlightbackground=(ACCENT if live else '#2c333b'))
            card.grid(row=i // 2, column=i % 2, sticky='nsew', padx=(0, 6 if i % 2 == 0 else 0), pady=(0, 6))
            top = tk.Frame(card, bg=BG_WELL)
            top.pack(fill='x', padx=8, pady=(6, 2))
            tk.Label(top, text=SCENE_LETTERS[i], bg=(ACCENT if snap else '#2c333b'), fg=(ACCENT_DARK if snap else DIM),
                     font=(FF, 10, 'bold'), width=2).pack(side='left')
            nm = (names[i] if i < len(names) and isinstance(names[i], str) else '').strip()
            tk.Label(top, text=nm or ('empty' if snap is None else ''), bg=BG_WELL, fg=(FG if snap else DIM),
                     font=(FF, 10, 'bold' if snap else 'normal'), anchor='w').pack(side='left', padx=8)
            if snap is None:
                continue
            on_flags = {c: bool(snap['pedals'].get(c + '_on')) for c in codes}
            strip = tk.Frame(card, bg=BG_WELL)
            strip.pack(fill='x', padx=8, pady=(2, 2))
            for n, c in enumerate(codes):
                ico = _get_small_pedal_icon(c, dim=not on_flags[c])
                if ico is not None:
                    tk.Label(strip, image=ico, bg=BG_WELL, bd=0).grid(row=n // 6, column=n % 6, padx=1, pady=1)
                else:
                    tk.Label(strip, text=PEDAL_ICON_SPECS[c][0], bg=BG_WELL, fg=(FG if on_flags[c] else DIM),
                             font=(FF, 8)).grid(row=n // 6, column=n % 6, padx=2)
            lit = [PEDAL_BOARD_NAMES[c] for c in codes if on_flags[c]]
            try:
                gdb = 20.0 * math.log10(max(1e-9, float(snap.get('in_gain', 1.0))))
            except (TypeError, ValueError):
                gdb = 0.0
            tk.Label(card, text=' · '.join(lit) or 'no pedals', bg=BG_WELL, fg=FG, font=(FF, 8), anchor='w', justify='left',
                     wraplength=230).pack(fill='x', padx=8)
            tk.Label(card, text=f'input {gdb:+.0f} dB', bg=BG_WELL, fg=DIM, font=(FF, 8), anchor='w').pack(fill='x', padx=8, pady=(0, 6))

    def _library_load(self):
        if self._lib_sel:
            self._load_profile_path(self._lib_sel)

    def _ms50g_post(self, fn):
        """Run fn on the UI thread. The MS-50G dialogs' worker threads queue their UI updates here instead of calling Tk."""
        self._ms50g_q.put(fn)

    def _ms50g_ui_init(self):
        """Call on the UI thread before opening an MS-50G dialog: creates the queue and starts its pump."""
        if getattr(self, '_ms50g_q', None) is None:
            self._ms50g_q = queue.Queue()
            self._ms50g_pump()

    def _ms50g_pump(self):
        try:
            while True:
                fn = self._ms50g_q.get_nowait()
                try:
                    fn()
                except tk.TclError:
                    pass
                except Exception as e:
                    _log_error('ms50g ui', type(e), e, e.__traceback__)
        except queue.Empty:
            pass
        try:
            self.after(60, self._ms50g_pump)
        except tk.TclError:
            pass

    def _ms50g_manage_dialog(self):
        """What SoloTone put on the MS-50G: list the amps and cabs, see which patches use them, remove an effect, clear a patch."""
        try:
            send = self._ms50g_send_module()
        except Exception as e:
            messagebox.showerror('Manage MS-50G', f'The MS-50G add-on could not load:\n{e}')
            return
        win = tk.Toplevel(self)
        win.title('MS-50G')
        win.configure(bg=PANEL)
        win.transient(self)
        body = tk.Frame(win, bg=PANEL, padx=16, pady=14)
        body.pack(fill='both', expand=True)
        tk.Label(body, text='Profiles on the pedal', bg=PANEL, fg=ACCENT, font=(FF, 11, 'bold'), anchor='w').pack(fill='x')
        tk.Label(body, text='Reading them makes the pedal step through all 50 (audible) and leaves it on number 50: turn the amp down first.',
                 bg=PANEL, fg=DIM, font=(FF, 9), anchor='w').pack(fill='x', pady=(2, 6))
        pf = tk.Frame(body, bg=PANEL)
        pf.pack(fill='both', expand=True)
        ptv = ttk.Treeview(pf, columns=('no', 'name', 'holds'), show='headings', height=10, selectmode='browse')
        for c, w, t in (('no', 40, 'No.'), ('name', 130, 'Name'), ('holds', 490, 'Effects')):
            ptv.heading(c, text=t)
            ptv.column(c, width=w, anchor='w', stretch=(c == 'holds'))
        psb = ttk.Scrollbar(pf, orient='vertical', command=ptv.yview)
        ptv.configure(yscrollcommand=psb.set)
        psb.pack(side='right', fill='y')
        ptv.pack(side='left', fill='both', expand=True)
        prow = tk.Frame(body, bg=PANEL)
        prow.pack(fill='x', pady=(8, 12))
        tk.Label(body, text='Amps and cabs SoloTone put on the pedal', bg=PANEL, fg=ACCENT, font=(FF, 11, 'bold'),
                 anchor='w').pack(fill='x')
        tk.Label(body, text='Close Zoom Effect Manager and any editor tab first. Zoom\'s own effects are never listed or touched.',
                 bg=PANEL, fg=DIM, font=(FF, 9), anchor='w').pack(fill='x', pady=(2, 8))
        cols = ('type', 'slot', 'file', 'label', 'used', 'size')
        tv = ttk.Treeview(body, columns=cols, show='headings', height=5, selectmode='extended')
        for c, w, t in (('type', 50, 'Type'), ('slot', 40, 'Slot'), ('file', 110, 'File'), ('label', 90, 'Label'),
                        ('used', 300, 'Used in profiles (after reading them)'), ('size', 70, 'Bytes')):
            tv.heading(c, text=t)
            tv.column(c, width=w, anchor='w')
        tv.pack(fill='x')
        status = tk.Label(body, text='', bg=PANEL, fg=DIM, font=(FF, 9), anchor='w', justify='left', wraplength=620)
        status.pack(fill='x', pady=(6, 0))
        state = {'entries': [], 'scan': getattr(self, '_ms50g_scan', None)}
        btns = tk.Frame(body, bg=PANEL)
        btns.pack(fill='x', pady=(10, 0))
        row2 = tk.Frame(body, bg=PANEL)
        row2.pack(fill='x', pady=(8, 0))

        def say(t):
            self._ms50g_post(lambda: status.configure(text=t) if win.winfo_exists() else None)

        def bg(fn, done=None, busy='Working…'):
            """Open the pedal, run fn(pedal) off the UI thread, close it, then call done(result) on the UI thread."""
            def work():
                res, err = None, None
                try:
                    say(busy)
                    pedal = send.z.Pedal()
                    try:
                        res = fn(pedal)
                    finally:
                        pedal.close()
                except Exception as e:
                    err = e
                    _log_error('ms50g manage', type(e), e, e.__traceback__)
                def fin():
                    if not win.winfo_exists():
                        return
                    if err is not None:
                        status.configure(text=f'Failed: {err}')
                    elif done:
                        done(res)
                self._ms50g_post(fin)
            threading.Thread(target=work, daemon=True).start()

        def fill_profiles():
            sel = ptv.selection()
            ptv.delete(*ptv.get_children())
            ours = {send.patch_id(e['fxid']): '%s %s' % ('Amp' if e['kind'] == 'amp' else 'Cab', e['label'] or e['file'])
                    for e in state['entries']}
            for n, nm, ids in state['scan'] or []:
                known = [ours[i] for i in ids if i in ours]
                other = len(ids) - len(known)
                if other:
                    known.append('%d other effect%s' % (other, '' if other == 1 else 's'))
                ptv.insert('', 'end', iid=str(n), values=(n, nm, ', '.join(known) or 'empty'))
            if sel and ptv.exists(sel[0]):
                ptv.selection_set(sel[0]); ptv.see(sel[0])

        def picked(_e=None):
            if ptv.selection():
                patch_v.set(ptv.selection()[0])

        def send_here():
            n = ptv.selection()[0] if ptv.selection() else None
            self._ms50g_send_dialog(patch=n)

        def fill():
            fill_profiles()
            tv.delete(*tv.get_children())
            for i, e in enumerate(state['entries']):
                used = ''
                if state['scan'] is not None:
                    pu = send.patches_using(state['scan'], e)
                    used = ', '.join(f'{n} {nm}' for n, nm in pu) if pu else 'not used'
                tv.insert('', 'end', iid=str(i), values=('Amp' if e['kind'] == 'amp' else 'Cab', e['slot'], e['file'],
                                                         e['label'], used, e['size']))

        def refresh():
            def fn(pedal):
                files = pedal.list_files()
                return send.effect_files(files), len(files), pedal.usage()['free']
            def done(r):
                state['entries'], nfiles, free = r
                fill()
                status.configure(text=f'{len(state["entries"])} amp/cab effects of ours. {nfiles} files on the pedal, {free:,} bytes free.')
            bg(fn, done, 'Reading the pedal…')

        def scan():
            def fn(pedal):
                say('Reading all 50 patches. The pedal will cycle through them out loud…')
                return send.scan_patches(pedal)
            def done(r):
                state['scan'] = self._ms50g_scan = r
                fill()
                status.configure(text='Read all 50 profiles.')
            bg(fn, done, 'Reading all 50 profiles. The pedal will cycle through them out loud…')

        def remove():
            sel = [state['entries'][int(i)] for i in tv.selection()]
            if not sel:
                messagebox.showinfo('Manage MS-50G', 'Select one or more effects first.', parent=win)
                return
            warn = ''
            if state['scan'] is None:
                warn = '\n\nPatches have not been scanned: a patch that uses a removed effect will load with that slot empty.'
            else:
                hit = [(e['file'], send.patches_using(state['scan'], e)) for e in sel]
                hit = [f'{f}: patches ' + ', '.join(str(n) for n, _ in pu) for f, pu in hit if pu]
                if hit:
                    warn = '\n\nStill used by:\n' + '\n'.join(hit) + '\nThose slots will load empty.'
            if not messagebox.askyesno('Remove from the pedal?', 'Remove ' + ', '.join(e['file'] for e in sel) +
                                       ' from the pedal?' + warn, icon='warning', default='no', parent=win):
                return
            def fn(pedal):
                for e in sel:
                    send.remove_effect(pedal, e['file'], log=say)
                files = pedal.list_files()
                return send.effect_files(files), len(files), pedal.usage()['free']
            def done(r):
                state['entries'], nfiles, free = r
                fill()
                status.configure(text=f'Removed. {nfiles} files on the pedal, {free:,} bytes free. Power-cycle the pedal to refresh its effect list.')
            bg(fn, done, 'Removing…')

        def clear():
            try:
                n = int(patch_v.get())
                assert 1 <= n <= 50
            except Exception:
                status.configure(text='Patch number is 1 to 50.')
                return
            def fn(pedal):
                return send.patch_name(send.read_patch(pedal, n))
            def got(cur):
                if not messagebox.askyesno('Clear patch?', f'Patch {n} is "{cur}". Clear it to an empty patch? '
                                           'The old patch is saved in ms50g-bridge/pedal_backups.', icon='warning', default='no', parent=win):
                    status.configure(text='Cancelled. Nothing was changed.')
                    return
                def cleared(_r):
                    if state['scan'] is not None:
                        state['scan'] = self._ms50g_scan = [(i, 'Empty', []) if i == n else (i, nm, ids)
                                                            for i, nm, ids in state['scan']]
                        fill()
                    status.configure(text=f'Patch {n} cleared.')
                bg(lambda pedal: send.clear_patch(pedal, n, log=say), cleared, 'Clearing…')
            bg(fn, got, 'Reading the patch…')

        ttk.Button(btns, text='Refresh', command=refresh).pack(side='left')
        ttk.Button(btns, text='Remove selected', command=remove).pack(side='left', padx=8)
        ttk.Button(prow, text='Read profiles (audible)', command=scan).pack(side='left')
        ttk.Button(prow, text='Send current rig here…', command=send_here).pack(side='left', padx=8)
        ptv.bind('<<TreeviewSelect>>', picked)
        ptv.bind('<Double-1>', lambda e: send_here() if ptv.identify_row(e.y) else None)
        ttk.Button(btns, text='Close', command=win.destroy).pack(side='right')
        patch_v = tk.StringVar(value='')
        tk.Label(row2, text='Clear patch number', bg=PANEL, fg=FG, font=(FF, 10)).pack(side='left')
        ttk.Spinbox(row2, from_=1, to=50, width=4, textvariable=patch_v).pack(side='left', padx=6)
        ttk.Button(row2, text='Clear patch…', command=clear).pack(side='left')
        fill()
        refresh()

    def _ms50g_send_module(self):
        self._ms50g_ui_init()
        if getattr(self, '_ms50g_send_m', None) is None:
            import importlib.util
            f = pathlib.Path(self._ms50g.__file__).parent / 'ms50g_send.py'
            spec = importlib.util.spec_from_file_location('ms50g_send', f)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            self._ms50g_send_m = mod
        return self._ms50g_send_m

    def _ms50g_send_dialog(self, patch=None):
        """Send a NAM and up to two cab IRs to one patch (1-50) of a Zoom MS-50G. Shows the patch's current name and asks
        before overwriting it. Installs the amp/cab effect files on the pedal first if they are not there yet."""
        try:
            send = self._ms50g_send_module()
        except Exception as e:
            messagebox.showerror('Send to MS-50G', f'The MS-50G add-on could not load:\n{e}\n\nIt needs numpy, scipy and python-rtmidi.')
            return
        win = tk.Toplevel(self)
        win.title('Send to MS-50G')
        win.configure(bg=PANEL)
        win.transient(self)
        win.resizable(False, False)
        body = tk.Frame(win, bg=PANEL, padx=16, pady=14)
        body.pack(fill='both', expand=True)
        tk.Label(body, text='Send to the MS-50G', bg=PANEL, fg=ACCENT, font=(FF, 11, 'bold'), anchor='w').pack(fill='x')
        tk.Label(body, text='Amp, then up to two cabs, are written as one profile (a patch on the pedal). Effects not yet on the pedal are installed first.\n'
                            'Close Zoom Effect Manager and any editor tab first: only one program can use the pedal.',
                 bg=PANEL, fg=DIM, font=(FF, 9), justify='left', anchor='w').pack(fill='x', pady=(2, 8))
        paths = {'nam': tk.StringVar(value=getattr(self, '_current_nam_path', '') or ''),
                 'a': tk.StringVar(value=''), 'b': tk.StringVar(value='')}
        irs = [p for p in (getattr(self, '_current_ir_paths', None) or []) if p]
        if irs:
            paths['a'].set(irs[0])
        if len(irs) > 1:
            paths['b'].set(irs[1])
        def pick(var, title, types):
            f = filedialog.askopenfilename(parent=win, title=title, filetypes=types)
            if f:
                var.set(f)
                if var is paths['nam']:
                    label_v.set(self._ms50g.make_label(pathlib.Path(f).stem)[:8])
        def section(text):
            tk.Label(body, text=text, bg=PANEL, fg=DIM, font=(FF, 8, 'bold'), anchor='w').pack(fill='x', pady=(12, 3))
        def lbl(parent, text, row):
            tk.Label(parent, text=text, bg=PANEL, fg=FG, font=(FF, 10), anchor='w').grid(row=row, column=0, sticky='w', padx=(0, 12), pady=4)
        section('SOUND')
        grid = tk.Frame(body, bg=PANEL)
        grid.pack(fill='x')
        grid.columnconfigure(1, weight=1)
        for r, (label, key, title, types) in enumerate((
                ('Amp (NAM)', 'nam', 'Choose a NAM capture', [('NAM captures', '*.nam')]),
                ('Cab 1 (IR)', 'a', 'Choose a cab IR', [('WAV files', '*.wav')]),
                ('Cab 2 (IR)', 'b', 'Choose a cab IR', [('WAV files', '*.wav')]))):
            lbl(grid, label, r)
            ttk.Entry(grid, textvariable=paths[key], width=62).grid(row=r, column=1, sticky='ew', pady=4)
            ttk.Button(grid, text='Browse…', command=lambda k=key, t=title, ty=types: pick(paths[k], t, ty)).grid(row=r, column=2, padx=(8, 0))
            if key != 'nam':
                ttk.Button(grid, text='Clear', command=lambda k=key: paths[k].set('')).grid(row=r, column=3, padx=(6, 0))
            else:
                tk.Label(grid, text='', bg=PANEL).grid(row=r, column=3)
        section('ON THE PEDAL')
        pg = tk.Frame(body, bg=PANEL)
        pg.pack(fill='x')
        pg.columnconfigure(2, weight=1)
        patch_v, name_v = tk.StringVar(value=str(patch or 50)), tk.StringVar(value='')
        # The profile name defaults to the current profile's name (editable); the pedal shows 10 printable characters.
        cur_name = ''.join(ch for ch in self._rec_profile_name() if 0x20 <= ord(ch) <= 0x7E).strip()
        name_v.set(cur_name[:10])
        name_n, label_n = tk.StringVar(), tk.StringVar()
        def _cap(*_):
            v = name_v.get()
            clean = ''.join(ch for ch in v if 0x20 <= ord(ch) <= 0x7E)[:10]
            if clean != v:
                name_v.set(clean)
            name_n.set(f'{len(clean)} / 10')
        name_v.trace_add('write', _cap)
        _cap()
        label_v = tk.StringVar(value=self._ms50g.make_label(pathlib.Path(paths['nam'].get()).stem)[:8] if paths['nam'].get() else '')
        def _cap_label(*_):
            v = label_v.get()
            clean = ''.join(ch for ch in v if ch.isalnum() or ch in '-_')[:8]
            if clean != v:
                label_v.set(clean)
            label_n.set(f'{len(clean)} / 8')
        label_v.trace_add('write', _cap_label)
        _cap_label()
        lbl(pg, 'Profile number', 0)
        ttk.Spinbox(pg, from_=1, to=50, width=6, textvariable=patch_v).grid(row=0, column=1, sticky='w', pady=4)
        tk.Label(pg, text='which of the 50 patches on the pedal to write', bg=PANEL, fg=DIM, font=(FF, 9)).grid(row=0, column=2, sticky='w', padx=12)
        lbl(pg, 'Profile name', 1)
        ttk.Entry(pg, textvariable=name_v, width=16).grid(row=1, column=1, sticky='w', pady=4)
        tk.Label(pg, textvariable=name_n, bg=PANEL, fg=DIM, font=(FF, 9)).grid(row=1, column=2, sticky='w', padx=12)
        lbl(pg, 'Amp screen label', 2)
        ttk.Entry(pg, textvariable=label_v, width=16).grid(row=2, column=1, sticky='w', pady=4)
        lab_note = tk.Frame(pg, bg=PANEL)
        lab_note.grid(row=2, column=2, sticky='w', padx=12)
        tk.Label(lab_note, textvariable=label_n, bg=PANEL, fg=DIM, font=(FF, 9)).pack(side='left')
        tk.Label(lab_note, text='   cab labels come from the IR file names', bg=PANEL, fg=DIM, font=(FF, 9)).pack(side='left')
        bypass_v = tk.BooleanVar(value=False)
        ttk.Checkbutton(body, text='Also write a clean "Bypass" patch to the next number (step to it to bypass the amp)',
                        variable=bypass_v).pack(anchor='w', pady=(10, 0))
        log = tk.Text(body, height=8, width=84, wrap='word', bg=BG_WELL, fg=FG, relief='flat', font=(FF, 9),
                      highlightthickness=1, highlightbackground='#2c333b', state='disabled')
        log.pack(fill='x', pady=(10, 0))
        btns = tk.Frame(body, bg=PANEL)
        btns.pack(fill='x', pady=(10, 0))
        go = ttk.Button(btns, text='Send to pedal', style='Go.TButton')
        go.pack(side='left')
        ttk.Button(btns, text='Browse pedal profiles…', command=self._ms50g_manage_dialog).pack(side='left', padx=8)
        ttk.Button(btns, text='Close', command=win.destroy).pack(side='right')

        def say(text, append=False):
            def _do():
                try:
                    log.configure(state='normal')
                    if not append:
                        log.delete('1.0', 'end')
                    log.insert('end', text + '\n'); log.see('end'); log.configure(state='disabled')
                except tk.TclError:
                    pass
            self._ms50g_post(_do)

        def finish(enable=True):
            self._ms50g_post(lambda: go.configure(state='normal') if enable and win.winfo_exists() else None)

        def phase1():
            """Fit the cabs, open the pedal, read the target patch."""
            try:
                nam = paths['nam'].get().strip()
                plan = send.prepare(nam, [paths['a'].get().strip(), paths['b'].get().strip()], progress=lambda m: say(m),
                                    amp_label=label_v.get().strip() or None)
                patch_no = int(patch_v.get())
                name = name_v.get().strip()
                if not (1 <= patch_no <= 50) or not name or len(name) > 10:
                    raise ValueError('Patch number is 1 to 50 and the name is 1 to 10 characters.')
                say('Connecting to the pedal…')
                pedal = send.z.Pedal()
                try:
                    cur = send.patch_name(send.read_patch(pedal, patch_no))
                except Exception:
                    pedal.close(); raise
            except Exception as e:
                say(f'Not sent: {e}')
                finish()
                return
            def ask():
                if not win.winfo_exists():
                    pedal.close(); return
                bp = patch_no + 1 if bypass_v.get() and patch_no < 50 else None
                msg = (f'Patch {patch_no} on the pedal is "{cur}".\n\nReplace it with "{name}" (amp + {len(plan.cabs)} cab'
                       f'{"s" if len(plan.cabs) != 1 else ""}, about {plan.dsp} of 228 DSP)?')
                if bypass_v.get():
                    if bp is None:
                        msg += '\n\n(No bypass patch: patch 50 is the last one.)'
                    else:
                        msg += f'\n\nPatch {bp} will also be replaced with an empty "Bypass" patch.'
                if plan.warnings:
                    msg += '\n\nNote: ' + '; '.join(plan.warnings)
                if not messagebox.askyesno('Overwrite patch?', msg, icon='warning', default='no', parent=win):
                    pedal.close(); say('Cancelled. Nothing was changed on the pedal.'); finish(); return
                say('Sending…')
                threading.Thread(target=phase2, args=(pedal, plan, patch_no, name, bp), daemon=True).start()
            self._ms50g_post(ask)

        def phase2(pedal, plan, patch_no, name, bp):
            try:
                self._ms50g_scan = None                    # the pedal's profile list is about to change
                out = send.send(pedal, plan, patch_no, name, log=lambda m: say(m, True), bypass_patch_no=bp)
                say('\n'.join(out) + '\nDone. Select the patch on the pedal to play it.', True)
            except Exception as e:
                say(f'Failed: {e}\nCheck the pedal; the effect list backups are in ms50g-bridge/pedal_backups.', True)
                _log_error('ms50g send', type(e), e, e.__traceback__)
            finally:
                try:
                    pedal.close()
                except Exception:
                    pass
                finish()

        def start():
            go.configure(state='disabled')
            say('Starting…')
            threading.Thread(target=phase1, daemon=True).start()
        go.configure(command=start)

    def _lib_ms50g_export(self):
        """Export the selected Library profile's amp and cab as MS-50G .ZDL files (ms50g-bridge add-on). Writes files only."""
        self._ms50g_ui_init()
        if not self._lib_sel:
            messagebox.showinfo('Export to MS-50G', 'Pick a profile in the list first.')
            return
        path = self._lib_sel
        win = tk.Toplevel(self)
        win.title('Export to MS-50G')
        win.configure(bg=PANEL)
        win.transient(self)
        win.resizable(False, False)
        body = tk.Frame(win, bg=PANEL, padx=16, pady=14)
        body.pack(fill='both', expand=True)
        tk.Label(body, text=pathlib.Path(path).stem, bg=PANEL, fg=ACCENT, font=(FF, 11, 'bold'), anchor='w').pack(fill='x')
        tk.Label(body, text='Writes the amp and the cab as two Zoom .ZDL files. Nothing is sent to the pedal.\n'
                            'Reuse the same slot for the same sound: patches remember the slot.',
                 bg=PANEL, fg=DIM, font=(FF, 9), justify='left', anchor='w').pack(fill='x', pady=(2, 8))
        row = tk.Frame(body, bg=PANEL)
        row.pack(fill='x')
        amp_v, cab_v = tk.StringVar(value='1'), tk.StringVar(value='1')
        for label, var in (('Amp slot', amp_v), ('Cab slot', cab_v)):
            tk.Label(row, text=label, bg=PANEL, fg=FG, font=(FF, 10)).pack(side='left')
            ttk.Spinbox(row, from_=1, to=16, width=4, textvariable=var).pack(side='left', padx=(6, 18))
        log = tk.Text(body, height=9, width=72, wrap='word', bg=BG_WELL, fg=FG, relief='flat', font=(FF, 9),
                      highlightthickness=1, highlightbackground='#2c333b', state='disabled')
        log.pack(fill='x', pady=(10, 0))
        btns = tk.Frame(body, bg=PANEL)
        btns.pack(fill='x', pady=(10, 0))
        go = ttk.Button(btns, text='Choose folder and export…', style='Go.TButton')
        go.pack(side='left')
        ttk.Button(btns, text='Close', command=win.destroy).pack(side='right')

        def say(text):
            try:
                log.configure(state='normal'); log.delete('1.0', 'end'); log.insert('end', text); log.configure(state='disabled')
            except tk.TclError:
                pass

        def run():
            try:
                amp_slot, cab_slot = int(amp_v.get()), int(cab_v.get())
            except ValueError:
                say('Slots are numbers from 1 to 16.')
                return
            folder = filedialog.askdirectory(parent=win, title='Folder for the .ZDL files',
                                             initialdir=str(pathlib.Path(path).parent))
            if not folder:
                return
            go.configure(state='disabled')
            say('Fitting the cab and writing the files (a few seconds)…')

            def work():
                try:
                    lines, _ = self._ms50g.run_export(folder, profile=path, amp_slot=amp_slot, cab_slot=cab_slot)
                    msg = '\n'.join(lines)
                except self._ms50g.ExportError as e:
                    msg = f'Not exported: {e}'
                except Exception as e:
                    msg = f'Export failed: {e}'
                    _log_error('ms50g export', type(e), e, e.__traceback__)
                def done():
                    if win.winfo_exists():
                        say(msg)
                        go.configure(state='normal')
                try:
                    self._ms50g_post(done)
                except tk.TclError:
                    pass
            threading.Thread(target=work, daemon=True).start()
        go.configure(command=run)

    def _library_go_live(self):
        """Play the selected profile live on the Tank-G: it is loaded here and the pedal follows SoloTone (nothing is stored on
        the pedal). Already live? Loading the profile is enough, live mode sends the new one by itself."""
        if not self._lib_sel:
            self._lib_tg_say('Pick a profile first.', bad=True)
            return
        if self._live_state in ('off', 'error') and not self._confirm_live():
            return
        _trail('library -> tank-g live')
        self._load_profile_path(self._lib_sel)
        if self._live_state in ('off', 'error'):
            self._live_start()

    def _confirm_live(self):
        return messagebox.askyesno(
            'Go live',
            'Activate live profile?\n\nClick Go live again to go back to the previous preset on the Tank-G.')

    def _lib_slot_menu(self):
        api = self._tankg
        used = (self._tg_state or {}).get('presets', {}) if getattr(self, '_tg_state', None) else {}
        m = tk.Menu(self, tearoff=0, bg='#1c1c1c', fg=FG, activebackground=ACCENT, activeforeground=ACCENT_DARK, bd=0, font=(FF, 10))
        for n in range(32):
            lab = api.slot_label(n)
            txt = ('✓ ' if n == self._lib_slot else '   ') + lab + (f'   {used[n]}' if n in used else '')
            m.add_command(label=txt, columnbreak=(n > 0 and n % 8 == 0), command=lambda n=n: self._lib_slot_pick(n))
        try:
            b = self.lib_slot_btn
            m.tk_popup(b.winfo_rootx(), b.winfo_rooty() + b.winfo_height() + 2)
        finally:
            m.grab_release()

    def _lib_slot_pick(self, n):
        self._lib_slot = n
        self._safe_text(self.lib_slot_btn, 'Slot %s ▾' % self._tankg.slot_label(n))

    def _lib_tg_copy(self):
        """Copy the selected profile (as it is in the file; the rig here is not touched) into the chosen preset slot. The pedal
        is read first so a slot that is already in use can be named, and nothing is replaced without a clear yes."""
        if not self._lib_sel:
            self._lib_tg_say('Pick a profile first.', bad=True)
            return
        if self._live_state in ('live', 'starting', 'stopping') or getattr(self, '_tg_busy', False):
            self._lib_tg_say('Stop live mode first (click LIVE): the pedal can only do one thing at a time.', bad=True)
            return
        self._tg_refresh_ports()
        dev = self._tg_port_device()
        if not dev or not self.tg_port_var.get().endswith('(Tank-G)'):
            self._lib_tg_say('No Tank-G found. Plug it in, close the UltraRig page, and try again.', bad=True)
            return
        _trail('library -> tank-g slot')
        self._lib_copy_req = (self._lib_sel, self._lib_slot)
        self._tg_after_read = 'libcopy'
        self._tg_read()

    def _lib_copy_confirm(self):
        req, self._lib_copy_req = getattr(self, '_lib_copy_req', None), None
        if not req:
            return
        path, n = req
        api = self._tankg
        try:
            profile = json.loads(pathlib.Path(path).read_text(encoding='utf-8'))
        except Exception as e:
            self._lib_tg_say('Could not read that profile: %s' % e, bad=True)
            return
        name = profile.get('name') or pathlib.Path(path).stem
        used = self._tg_state['presets']
        label = api.slot_label(n)
        if not messagebox.askyesno(
                'Copy to the Tank-G',
                f'Send "{name}" to slot {label} on Tank-G?'):
            return
        overwrite = False
        if n in used:
            if not messagebox.askyesno(
                    'Replace this preset?',
                    f'Preset {label} already holds "{used[n]}".\n\nReplace it with "{name}"? This can\'t be undone.',
                    icon='warning', default='no'):
                return
            overwrite = True
        self._tg_start(self._tg_port_device(), save=True, slot=n, overwrite=overwrite, profile=profile)

    def _library_to_tankg(self):
        """Load the selected profile and play it on the Tank-G, without saving anything on the pedal (the Tank-G tab under
        Settings is where a slot is chosen and saved). Uses the port picked there; with none picked it takes the Tank-G it finds."""
        if not self._lib_sel:
            self._lib_tg_say('Pick a profile first.', bad=True)
            return
        if getattr(self, '_tg_busy', False):
            return
        self._tg_refresh_ports()
        if not self._tg_port_device():
            self._lib_tg_say('No Tank-G found. Plug it in, close the UltraRig page, and try again.', bad=True)
            return
        _trail('library -> tank-g')
        self._load_profile_path(self._lib_sel)
        self._tg_play()

    def _lib_tg_say(self, text, bad=False):
        lbl = getattr(self, 'lib_tg_lbl', None)
        if lbl is not None:
            try:
                lbl.configure(text=text, fg=RED if bad else FG)
            except tk.TclError:
                pass

    def _apply_theme(self, accent_hex, bg_hex):
        """Change the accent/background color and rebuild the whole UI to
        match. Most of this app's widgets are plain tk.Label/tk.Frame
        with a literal bg=PANEL/fg=FG etc. handed to Tk once at creation
        time — unlike a ttk widget, a raw tk widget never re-reads a
        Python variable later, so simply reassigning the ACCENT/BG
        globals wouldn't change anything already on screen. Rebuilding
        every widget is what makes that assignment actually visible:
        each _tab_*()/_build_footer() call reads the current value of
        these globals fresh, the same way _rebuild_pedals_ui() already
        does for a single tab after a profile load, just applied to the
        whole window."""
        global ACCENT, BG
        ACCENT = accent_hex
        BG = bg_hex
        _recompute_derived_theme()
        self._save_session()
        self._full_rebuild_ui()

    def _choose_accent_color(self):
        _, hex_color = colorchooser.askcolor(color=ACCENT, title='Choose accent color', parent=self)
        if hex_color:
            self._apply_theme(hex_color, BG)

    def _choose_bg_color(self):
        _, hex_color = colorchooser.askcolor(color=BG, title='Choose background color', parent=self)
        if hex_color:
            self._apply_theme(ACCENT, hex_color)

    def _reset_theme(self):
        self._apply_theme(DEFAULT_ACCENT, DEFAULT_BG)

    def _full_rebuild_ui(self):
        _trail('full UI rebuild')
        selected_idx = None
        nb = getattr(self, '_notebook', None)
        if nb is not None:
            try:
                selected_idx = nb.index(nb.select())
            except Exception:
                pass
        for child in self.winfo_children():
            child.destroy()
        self._style()
        self._build()
        if selected_idx is not None:
            try:
                self._notebook.select(selected_idx)
            except Exception:
                pass

    # ── footer (always-visible tuner strip) ──────────────────

    def _build_footer(self):
        # Two-row footer: top row = tuner display + controls + pitch pipe + A4/transpose
        #                 bottom row = tuning preset selector + 6-string readout
        foot = tk.Frame(self, bg=BG_WELL)
        foot.pack(side='bottom', fill='x')

        # ── record strip: one click to record, meter always live ─
        rs = tk.Frame(foot, bg='#0a0d10')
        rs.pack(fill='x', ipady=3)
        self.rec_btn = tk.Button(rs, text='●  REC', font=(FF,10,'bold'), width=9,
                                  bg='#2c333b', fg=RED, activebackground=RED,
                                  activeforeground='white', relief='flat', bd=0,
                                  command=self._rec_toggle)
        self.rec_btn.pack(side='left', padx=(10,8), pady=2)
        self.rec_time_lbl = tk.Label(rs, text='00:00.0', bg='#0a0d10', fg=DIM,
                                      font=(FF,12,'bold'), width=7)
        self.rec_time_lbl.pack(side='left')
        self.rec_meter = tk.Canvas(rs, width=190, height=12, bg=BG_WELL,
                                    highlightthickness=1, highlightbackground='#2c333b')
        self.rec_meter.pack(side='left', padx=8)
        tk.Checkbutton(rs, text='Dry track', variable=self.rec_dry_var, bg='#0a0d10', fg=DIM,
                       selectcolor='#2a3540', activebackground='#0a0d10',
                       activeforeground=FG, font=(FF,9)).pack(side='left')
        # Raw tk.Buttons (like REC beside them) so the strip stays slim —
        # the ttk buttons' padding would make this row twice as tall.
        btn_kw = dict(font=(FF,9), bg='#2c333b', fg=FG, activebackground='#3a4048',
                      activeforeground=FG, disabledforeground=DIM, relief='flat', bd=0,
                      padx=10, pady=2, state='disabled')
        self.rec_folder_btn = tk.Button(rs, text='Folder', command=self._rec_reveal_last, **btn_kw)
        self.rec_folder_btn.pack(side='right', padx=(0,10), pady=2)
        self.rec_open_btn = tk.Button(rs, text='Open', command=self._rec_open_last, **btn_kw)
        self.rec_open_btn.pack(side='right', padx=4, pady=2)
        self.rec_status_lbl = tk.Label(rs, text='', anchor='w', bg='#0a0d10', fg=DIM, font=(FF,9))
        self.rec_status_lbl.pack(side='left', fill='x', expand=True, padx=8)
        self._rec_update_status()

        # ── top row ──────────────────────────────────────────────
        self._tuner_panel = tp = tk.Frame(foot, bg=BG_WELL)
        tp.pack(fill='x')
        top = tk.Frame(tp, bg=BG_WELL)
        top.pack(fill='x', padx=8, pady=(6, 2))

        # card 1: the note being played. A fixed-size card, so it looks the same whether or not a note is sounding
        nc = self._card(top, None, pad=(10, 6))
        nc.outer.pack(side='left', padx=(0, 8))
        self.gauge_c = tk.Canvas(nc, width=110, height=68, bg=PANEL, highlightthickness=0)
        self.gauge_c.pack(side='left')
        info = tk.Frame(nc, bg=PANEL, width=84, height=68)
        info.pack(side='left', padx=(6, 0))
        info.pack_propagate(False)
        self.foot_note = tk.Label(info, text='—', bg=PANEL, fg=ACCENT, font=(FF, 26, 'bold'))
        self.foot_note.pack(expand=True)
        self.foot_freq = tk.Label(info, text='', bg=PANEL, fg=DIM, font=(FF, 9))
        self.foot_freq.pack(pady=(0, 6))
        self.foot_cents = tk.Label(nc, text='', bg=PANEL, fg=DIM, font=(FF, 11), width=6)
        self.foot_cents.pack(side='left')

        # card 2: status, start button and the beat light (visible on every tab, so a muted metronome can still be
        # watched silently while recording loops)
        cc = self._card(top, None, pad=(12, 6))
        cc.outer.pack(side='left', padx=(0, 8), fill='y')
        cin = tk.Frame(cc, bg=PANEL)
        cin.pack(expand=True)
        self.foot_status = tk.Label(cin, text='Tuner stopped', bg=PANEL, fg=DIM, font=(FF, 10), width=21, anchor='w')
        self.foot_status.pack(anchor='w')
        row2 = tk.Frame(cin, bg=PANEL)
        row2.pack(anchor='w', pady=(6, 0))
        self.tuner_btn = self._mini_btn(row2, '🎤 START', self._toggle_tuner, width_px=104)
        self.tuner_btn.pack(side='left')
        beat_frame = tk.Frame(row2, bg=PANEL)
        beat_frame.pack(side='left', padx=(14, 0))
        tk.Label(beat_frame, text='Beat', bg=PANEL, fg=DIM, font=(FF, 8)).pack(side='left', padx=(0, 4))
        self.beat_light = tk.Canvas(beat_frame, width=20, height=20, bg=PANEL, highlightthickness=0)
        self.beat_light.pack(side='left')
        self._beat_light_oval = self.beat_light.create_oval(2, 2, 18, 18, fill='#2c333b', outline='')

        # card 3: pitch pipe
        pc = self._card(top, None, pad=(10, 6))
        pc.outer.pack(side='left', padx=(0, 8), fill='y')
        tk.Label(pc, text='PITCH PIPE', bg=PANEL, fg=DIM, font=(FF, 8, 'bold')).pack(anchor='w')
        nr = tk.Frame(pc, bg=PANEL)
        nr.pack(pady=(4, 0))
        self.pp_playing_idx = None
        self.pp_buttons = []
        for i, n in enumerate(NOTE_NAMES):
            b = tk.Button(nr, text=n, width=3, font=(FF, 7, 'bold'), bg='#1e252d', fg=FG,
                          activebackground=ACCENT, relief='flat', bd=0,
                          command=lambda idx=i: self._toggle_pitch_pipe(idx))
            b.grid(row=i // 6, column=i % 6, padx=1, pady=1, ipady=2)
            self.pp_buttons.append(b)

        # card 4: A4, stop tone, about, and the transposition (a pop-up menu rather than a drop-down box)
        rc = self._card(top, None, pad=(10, 6))
        rc.outer.pack(side='left', fill='y')       # next to the others, not pushed to the far edge
        a4r = tk.Frame(rc, bg=PANEL)
        a4r.pack(anchor='e')
        tk.Label(a4r, text='A4', bg=PANEL, fg=DIM, font=(FF, 8, 'bold')).pack(side='left', padx=(0, 4))
        self._mini_btn(a4r, '−', lambda: self._nudge_a4(-1), width_px=26).pack(side='left')
        self.a4_lbl = tk.Label(a4r, text='440', bg=PANEL, fg=FG, font=(FF, 10), width=4)
        self.a4_lbl.pack(side='left')
        self._mini_btn(a4r, '+', lambda: self._nudge_a4(1), width_px=26).pack(side='left')
        self._mini_btn(a4r, 'Stop tone', self._stop_pitch_pipe).pack(side='left', padx=(8, 4))
        self._mini_btn(a4r, 'About', self._show_about).pack(side='left')
        trow = tk.Frame(rc, bg=PANEL)
        trow.pack(anchor='e', pady=(6, 0))
        tk.Label(trow, text='TRANSPOSE', bg=PANEL, fg=DIM, font=(FF, 8, 'bold')).pack(side='left', padx=(0, 6))
        self.trans_btn = self._mini_btn(trow, self.trans_var.get() + ' ▾', None, width_px=130)
        self.trans_btn.pack(side='left')
        self.trans_btn.bind('<Button-1>', lambda e: self._choice_menu(self.trans_btn, list(TRANSPOSITIONS.keys()), self.trans_var))
        self.trans_var.trace_add('write', lambda *_a: self._safe_text(self.trans_btn, self.trans_var.get() + ' ▾'))

        # ── bottom row: tuning preset + string readout ───────────
        bot = self._card(tp, None, pad=(10, 4))
        bot.outer.pack(fill='x', padx=8, pady=(2, 6))

        # Packed side='right' and FIRST, before any of this row's
        # left-packed content below — Tk's packer allocates cavity space
        # in pack-call order regardless of side, so claiming this button's
        # space first guarantees it always gets mapped even if the
        # variable-width cents label (str_cents_lbl, packed last, grows
        # once the tuner is actually running) would otherwise have eaten
        # the room. The top row (A4/transpose/Stop tone/About) was tried
        # first and had no slack left for this even in a much wider
        # window — this row had ~80px free instead. Raw tk.Button (not
        # ttk) for the same reason as REC/ARM and the IR A/B buttons: it
        # needs a dynamic per-instance color to read as "engaged".
        self.panic_var = tk.BooleanVar(value=False)
        self.panic_var.trace_add('write', lambda *_a: self._lpd8_refresh_leds())
        self.panic_btn = tk.Button(rs, text='PANIC', font=(FF,8,'bold'), width=7,
                                    bg=BG_WELL, fg=RED, activebackground=RED,
                                    activeforeground=BG_WELL, relief='flat',
                                    command=self._toggle_panic)
        # PANIC lives in the always-visible strip, so it stays reachable when the tuner is folded away
        self.panic_btn.pack(side='right', padx=(0,10), pady=2, before=self.rec_folder_btn)
        self.tuner_fold_btn = tk.Button(rs, text='Tuner ▴', font=(FF,9), bg='#2c333b', fg=FG,
                                         activebackground='#3a4048', activeforeground=FG, relief='flat', bd=0,
                                         padx=10, pady=2, command=lambda: self._tuner_panel_set(not self._tuner_open))
        self.tuner_fold_btn.pack(side='right', padx=(0,8), pady=2, before=self.rec_folder_btn)
        self._tuner_open = True
        if HAS_PIL:
            try:
                im = Image.new('RGBA', (80, 80), (0, 0, 0, 0))
                d = ImageDraw.Draw(im)
                col = (230, 235, 240, 255)
                d.line([(28, 6), (28, 40)], fill=col, width=9)           # two prongs
                d.line([(52, 6), (52, 40)], fill=col, width=9)
                d.arc([28, 24, 52, 56], 0, 180, fill=col, width=9)        # the U at their foot
                d.line([(40, 54), (40, 76)], fill=col, width=9)           # handle
                self._fork_img = ImageTk.PhotoImage(im.resize((18, 18), Image.LANCZOS))
                _UI_IMAGE_REFS.append(self._fork_img)
                self.tuner_fold_btn.configure(image=self._fork_img, compound='left')
            except Exception:
                pass
        self._tuner_panel_set(False)      # folded by default; a saved session may reopen it

        tk.Label(bot, text='Instrument:', bg=PANEL, fg=DIM, font=(FF,9)
                 ).pack(side='left', padx=(10,4))
        self.instrument_var = tk.StringVar(value='guitar')
        for val, txt in [('guitar', 'Guitar'), ('bass', 'Bass')]:
            tk.Radiobutton(bot, text=txt, variable=self.instrument_var, value=val,
                           bg=PANEL, fg=DIM, selectcolor='#2a3540',
                           activebackground=PANEL, font=(FF,9),
                           command=self._instrument_changed).pack(side='left')

        tk.Label(bot, text='Tuning:', bg=PANEL, fg=DIM, font=(FF,9)
                 ).pack(side='left', padx=(14,4))
        self._tuning_values = list(GUITAR_TUNINGS.keys())
        self.tuning_btn = self._mini_btn(bot, self.tuning_var.get() + ' ▾', None, width_px=190)
        self.tuning_btn.pack(side='left', padx=(0, 14))
        self.tuning_btn.bind('<Button-1>', lambda e: self._choice_menu(
            self.tuning_btn, self._tuning_values, self.tuning_var, self._reset_string_highlights))
        self.tuning_var.trace_add('write', lambda *_a: self._safe_text(self.tuning_btn, self.tuning_var.get() + ' ▾'))

        # 6 string boxes: low E to high e, left to right
        STRING_LABELS = ['6\nE', '5\nA', '4\nD', '3\nG', '2\nB', '1\ne']
        self.str_boxes   = []
        self.str_labels  = []
        str_frame = tk.Frame(bot, bg=PANEL); str_frame.pack(side='left')
        for i in range(6):
            f = tk.Frame(str_frame, bg='#1a2128', width=48, height=34,
                         highlightthickness=1, highlightbackground='#2c333b')
            f.pack(side='left', padx=2)
            f.pack_propagate(False)
            # string number + note name from preset
            lbl = tk.Label(f, text=STRING_LABELS[i], bg='#1a2128', fg=DIM,
                           font=(FF, 7), justify='center')
            lbl.pack(expand=True)
            self.str_boxes.append(f)
            self.str_labels.append(lbl)

        # cents-to-target label (shown next to string boxes)
        self.str_cents_lbl = tk.Label(bot, text='', bg=PANEL, fg=DIM, font=(FF,9))
        self.str_cents_lbl.pack(side='left', padx=8)

        self._draw_gauge(0)
        self._reset_string_highlights()

    # ── helpers ──────────────────────────────────────────────

    def _scale(self, parent, lo, hi, cmd, start, length=280, orient='horizontal', **kw):
        s = ttk.Scale(parent, from_=lo, to=hi, orient=orient,
                      length=length, **kw)
        self._updating = True; s.set(start); self._updating = False
        def _cmd(v):
            if not self._updating: cmd(v)
        s.configure(command=_cmd)
        return s

    def _sec(self, parent, title, color=None, group=None, default_collapsed=False):
        """A titled section. The header is clickable to collapse/expand
        the section's body — state is kept in self._section_collapsed
        (keyed by title) and persisted through the session file, so
        sections stay collapsed the way the user left them next launch.

        color defaults to None (rather than =ACCENT) deliberately: a
        default argument value is evaluated once, when the method is
        defined, so =ACCENT would freeze every section header at
        whatever ACCENT happened to be at import time — invisible to
        App._apply_theme()'s later reassignment of that same global.
        Reading it here instead means every call sees the live color.

        group, if given, makes this an accordion member: expanding this
        section force-collapses every other section registered under the
        same group name (self._section_groups), so at most one member of
        the group is ever open — used for the Pedals tab's 8 effect
        sections (see PEDALS_ACCORDION_GROUP), left None everywhere else
        so every other tab keeps its existing independent collapse
        behavior. default_collapsed sets this section's initial state
        when the session file has no saved entry for `title` yet — the
        Pedals tab uses this to start on Compressor only.
        """
        if color is None:
            color = ACCENT
        card = self._card(parent, None, pack=True)
        outer = card.outer
        inner = tk.Frame(card, bg=PANEL)
        collapsed = self._section_collapsed.get(title, default_collapsed)
        hdr = tk.Label(card, text=self._sec_hdr_text(title, collapsed), bg=PANEL, fg=color,
                       font=(FF,11,'bold'), anchor='w', cursor='hand2')
        hdr.pack(fill='x')

        # Registered for every section (not just grouped ones) — generic
        # bookkeeping that _jump_to_pedal_section() and the accordion
        # logic below both rely on to reach a DIFFERENT section's own
        # toggle/collapse from outside its closure.
        self._section_outer_by_title[title] = outer
        if group is not None:
            self._section_groups.setdefault(group, []).append(title)

        def _toggle(event=None):
            now = not self._section_collapsed.get(title, default_collapsed)
            self._section_collapsed[title] = now
            if now: inner.pack_forget()
            else:   inner.pack(fill='x', pady=(4,0))
            hdr.configure(text=self._sec_hdr_text(title, now))
            hook = getattr(self, '_on_section_toggled', None)
            if hook is not None:
                hook()          # the Pedalboard outlines the tile of whichever pedal is open
            if group is not None and not now:
                # Just expanded, and part of an accordion group — collapse
                # every other member so only this one stays open.
                for other_title in self._section_groups.get(group, []):
                    if other_title == title:
                        continue
                    other_outer = self._section_outer_by_title.get(other_title)
                    fc = getattr(other_outer, '_force_collapse', None) if other_outer else None
                    if fc is not None:
                        fc()

        hdr.bind('<Button-1>', _toggle)
        if not collapsed:
            inner.pack(fill='x', pady=(4,0))

        def _force_expand():
            """Expand this section if it's currently collapsed, otherwise
            do nothing — used by _jump_to_pedal_section() so clicking a
            collapsed pedal's status icon actually reveals its controls
            instead of scrolling to a closed header."""
            if self._section_collapsed.get(title, default_collapsed):
                _toggle()

        def _force_collapse():
            """Collapse this section if it's currently expanded, otherwise
            do nothing — the other half of the accordion group logic
            above (one section's expand forces every sibling's collapse)."""
            if not self._section_collapsed.get(title, default_collapsed):
                _toggle()

        outer._force_expand = _force_expand
        outer._force_collapse = _force_collapse
        return inner

    @staticmethod
    def _sec_hdr_text(title, collapsed):
        return f"  {'▶' if collapsed else '▼'} {title}"

    def _knob_row(self, parent, label, lo, hi, default, cb, fmt=None, length=260):
        row = tk.Frame(parent, bg=PANEL); row.pack(fill='x', padx=10, pady=4)
        tk.Label(row, text=label, bg=PANEL, fg=FG,
                 font=(FF,11), width=22, anchor='w').pack(side='left')
        val_var = tk.StringVar(value=(fmt(default) if fmt else f'{default:+.0f} dB'))
        def _cmd(v):
            fv = float(v)
            val_var.set(fmt(fv) if fmt else f'{fv:+.1f} dB')
            cb(fv)
        sl = self._scale(row, lo, hi, _cmd, default, length=length)
        sl.pack(side='left', padx=8)
        tk.Label(row, textvariable=val_var, bg=PANEL, fg=DIM,
                 font=(FF,10), width=10).pack(side='left')
        return sl, val_var

    def _scrollable(self, parent, autohide=False):
        """Return the inner frame of a canvas with a vertical scrollbar. With autohide, the scrollbar only shows
        while the content is taller than the canvas."""
        c   = tk.Canvas(parent, bg=BG, highlightthickness=0)
        vsb = ttk.Scrollbar(parent, orient='vertical', command=c.yview)
        if autohide:
            def _set(lo, hi):
                if float(lo) <= 0.0 and float(hi) >= 1.0:
                    vsb.pack_forget()
                elif not vsb.winfo_ismapped():
                    vsb.pack(side='right', fill='y', before=c)
                vsb.set(lo, hi)
            c.configure(yscrollcommand=_set)
        else:
            c.configure(yscrollcommand=vsb.set)
            vsb.pack(side='right', fill='y')
        c.pack(side='left', fill='both', expand=True)
        inner = tk.Frame(c, bg=BG)
        wid   = c.create_window((0,0), window=inner, anchor='nw')
        def _resize(e):
            c.configure(scrollregion=c.bbox('all'))
            c.itemconfig(wid, width=e.width)
        inner.bind('<Configure>', _resize)
        c.bind('<Configure>', lambda e: c.itemconfig(wid, width=e.width))
        return inner

    # ── TAB 1: I/O & Levels ──────────────────────────────────

    def _build_io_pages(self, pin, pout):
        """The Input tile's page (audio input, input gain, noise gate, hum filter) and the Output tile's page (audio
        output, levels, master volume), as cards."""
        # ── devices ──────────────────────────────────────────
        dev_sec = self._pcard(pin, 'Audio input')

        # Host API filter — Windows reports the same physical device once per
        # API it's reachable through, so leaving this unfiltered turns a
        # handful of real devices into dozens of near-duplicates. Defaults to
        # WASAPI, whose names match Windows' own Sound Settings.
        self._hostapis = host_api_names()
        ha_row = tk.Frame(dev_sec, bg=PANEL); ha_row.pack(fill='x', padx=10, pady=(5,2))
        tk.Label(ha_row, text='Host API:', bg=PANEL, fg=FG,
                 font=(FF,11), width=9).pack(side='left')
        ha_values = self._hostapis + ['All host APIs']
        self.hostapi_var = tk.StringVar(value=(self._hostapis[0] if self._hostapis else 'All host APIs'))
        self.hostapi_box = ttk.Combobox(ha_row, textvariable=self.hostapi_var,
                                         state='readonly', width=24, values=ha_values)
        self.hostapi_box.pack(side='left', padx=4)
        tk.Label(ha_row,
                 text="WASAPI names match Windows' Sound Settings; try WDM-KS for exclusive-mode low latency.",
                 bg=PANEL, fg=DIM, font=(FF,9)).pack(side='left', padx=6)
        self.hostapi_box.bind('<<ComboboxSelected>>', self._hostapi_changed)

        self.amp_inputs  = list_inputs(self._current_host_api())
        self.amp_in_var  = tk.StringVar(value=self.amp_inputs[0][1])

        r1 = tk.Frame(dev_sec, bg=PANEL); r1.pack(fill='x', padx=10, pady=5)
        tk.Label(r1, text='Input:', bg=PANEL, fg=FG,
                 font=(FF,11), width=9).pack(side='left')
        self.amp_in_box = ttk.Combobox(r1, textvariable=self.amp_in_var,
                                        state='readonly', width=48,
                                        values=[l for _,l in self.amp_inputs])
        self.amp_in_box.pack(side='left', padx=4)
        self.amp_in_box.bind('<<ComboboxSelected>>', self._input_changed)
        ttk.Button(r1, text='⟳', width=3,
                   command=self._refresh_devices).pack(side='left', padx=4)

        # Tuner device (shared label)
        self.t_inputs  = self.amp_inputs
        self.t_dev_var = tk.StringVar(value=self.amp_inputs[0][1])
        r1b = tk.Frame(dev_sec, bg=PANEL); r1b.pack(fill='x', padx=10, pady=2)
        tk.Label(r1b,
                 text='Tuner input shares the amp input while the amp is running, '
                      'or pick one separately:',
                 bg=PANEL, fg=DIM, font=(FF,10)).pack(side='left')
        self.t_dev_box = ttk.Combobox(r1b, textvariable=self.t_dev_var,
                                       state='readonly', width=24,
                                       values=[l for _,l in self.t_inputs])
        self.t_dev_box.pack(side='left', padx=4)
        self.t_dev_box.bind('<<ComboboxSelected>>', self._tuner_dev_changed)
        # Sync self.tuner.device to the displayed selection immediately —
        # otherwise it stays None (system default input, often the wrong
        # device) until the user manually touches this dropdown, which
        # made standalone tuning (amp not running) silently listen to the
        # wrong mic and never detect a plucked string.
        self.tuner.device = next((i for i,l in self.t_inputs
                                   if l == self.t_dev_var.get()), None)

        out_sec = self._pcard(pout, 'Audio output')
        self.amp_out_devs = list_outputs(self._current_host_api())
        self.amp_out_var = tk.StringVar(value=self.amp_out_devs[0][1])
        r2 = tk.Frame(out_sec, bg=PANEL); r2.pack(fill='x', padx=10, pady=5)
        tk.Label(r2, text='Output:', bg=PANEL, fg=FG,
                 font=(FF,11), width=9).pack(side='left')
        self.amp_out_box = ttk.Combobox(r2, textvariable=self.amp_out_var, state='readonly',
                                         width=48, values=[l for _,l in self.amp_out_devs])
        self.amp_out_box.pack(side='left', padx=4)

        bs_row = tk.Frame(out_sec, bg=PANEL); bs_row.pack(fill='x', padx=10, pady=5)
        tk.Label(bs_row, text='Block size:', bg=PANEL, fg=FG,
                 font=(FF,11), width=9).pack(side='left')
        # 64/128 dropped: with a full NAM+IR chain loaded they don't keep up
        # in real-time even after the build-37 speedups (IR convolution cost
        # doesn't shrink with block size the way NAM's now does). 256 is the
        # lowest size confirmed to hold up in real-world testing.
        self.bs_var = tk.StringVar(value='256')
        ttk.Combobox(bs_row, textvariable=self.bs_var, width=7, state='readonly',
                     values=['256','512','1024','2048']).pack(side='left', padx=4)
        tk.Label(bs_row, text='samples  (lower = less latency, more CPU — 256 is the lowest usable with NAM/IR loaded)',
                 bg=PANEL, fg=DIM, font=(FF,10)).pack(side='left', padx=6)

        # ── levels ────────────────────────────────────────────
        lvl_in = self._pcard(pin, 'Input level')
        self.in_gain_sl,  self.in_gain_val  = self._knob_row(
            lvl_in, 'Input Gain (dB)',  -12, 24,  0, self._set_in_gain)
        lvl_sec = self._pcard(pout, 'Levels')
        self.out_gain_sl, self.out_gain_val = self._knob_row(
            lvl_sec, 'Output Gain (dB)', *OUT_GAIN_RANGE_DB, -6, self._set_out_gain)
        match_row = tk.Frame(lvl_sec, bg=PANEL); match_row.pack(fill='x', padx=10, pady=(0,4))
        self.match_btn = ttk.Button(match_row, text='Match level', command=self._match_level)
        self.match_btn.pack(side='left')
        self.match_lbl = tk.Label(match_row,
            text=f'Sets Output Gain so this sound lands at {LEVEL_MATCH_TARGET_DB:.0f} dBFS RMS, like every other matched profile',
            bg=PANEL, fg=DIM, font=(FF,10), anchor='w')
        self.match_lbl.pack(side='left', padx=10)
        self.master_sl, self.master_val = self._knob_row(
            lvl_sec, 'Master Volume (dB)', *MASTER_RANGE_DB, 0, self._set_master)
        tk.Label(lvl_sec, text='Master Volume is global — profiles never change it. Output Gain is saved per profile.',
                 bg=PANEL, fg=DIM, font=(FF,10), anchor='w').pack(fill='x', padx=10, pady=(0,6))

        # ── noise gate ───────────────────────────────────────
        gate_sec = self._pcard(pin, 'Noise gate')
        self.gate_sl, self.gate_val = self._knob_row(
            gate_sec, 'Threshold',  0, 60, 40, self._set_gate,
            fmt=lambda v: f'{-v:.0f} dBFS')
        gm_row = tk.Frame(gate_sec, bg=PANEL); gm_row.pack(fill='x', padx=10, pady=4)
        tk.Label(gm_row, text='Type', bg=PANEL, fg=FG, font=(FF,11), width=22, anchor='w').pack(side='left')
        self.gate_mode_var = tk.StringVar(value=self.amp.gate_mode)
        for val, txt in (('standard', 'Standard'), ('smart', 'Smart')):
            tk.Radiobutton(gm_row, text=txt, variable=self.gate_mode_var, value=val,
                           bg=PANEL, fg=FG, selectcolor='#2a3540', activebackground=PANEL,
                           command=self._set_gate_mode).pack(side='left', padx=6)
        tk.Label(gm_row, text='Smart: opens at the threshold, closes 6 dB lower, holds, then fades out gently',
                 bg=PANEL, fg=DIM, font=(FF,9)).pack(side='left', padx=8)
        # extra controls that only the Smart gate uses (shown/hidden by _gate_refresh_ui)
        self.gate_smart_frame = tk.Frame(gate_sec, bg=PANEL)
        self._gate_widgets = {}
        for label, attr, lo, hi, default, fmt in (
                ('Depth (how far it closes)', 'gate_range', 6, 90, SMART_GATE_RANGE_DB, lambda v: f'-{v:.0f} dB'),
                ('Hold', 'gate_hold', 0, 300, SMART_GATE_HOLD_MS, lambda v: f'{v:.0f} ms'),
                ('Release', 'gate_release', 20, 1000, SMART_GATE_RELEASE_MS, lambda v: f'{v:.0f} ms'),
                ('Hush (fade into the noise)', 'gate_hush', 0.0, 1.0, SMART_GATE_HUSH, lambda v: f'{int(v*100)}%')):
            sl, vv = self._knob_row(self.gate_smart_frame, label, lo, hi, default,
                                    (lambda v, a=attr: setattr(self.amp, a, float(v))), fmt=fmt)
            self._gate_widgets[attr] = (sl, vv, fmt)
        self._gate_refresh_ui()

        # ── hum filter ────────────────────────────────────────
        hum_sec = self._pcard(pin, 'Hum filter')
        hum_row = tk.Frame(hum_sec, bg=PANEL); hum_row.pack(fill='x', padx=10, pady=6)
        self.hum_var = tk.BooleanVar(value=False)
        self.hum_var.trace_add('write', lambda *_a: self._lpd8_refresh_leds())
        ttk.Checkbutton(hum_row, text='Enabled  (notches mains hum — 60/120/180 Hz or 50/100/150 Hz)',
                        variable=self.hum_var,
                        command=lambda: setattr(self.amp.hum, 'on', self.hum_var.get())
                        ).pack(side='left')
        self.hum_hz_var = tk.StringVar(value='60')
        for val, txt in [('60', '60 Hz'), ('50', '50 Hz')]:
            tk.Radiobutton(hum_row, text=txt, variable=self.hum_hz_var, value=val,
                           bg=PANEL, fg=FG, selectcolor='#2a3540', activebackground=PANEL,
                           command=lambda: self.amp.hum.set_base(float(self.hum_hz_var.get()))
                           ).pack(side='left', padx=(14,0))

    def _current_host_api(self):
        v = getattr(self, 'hostapi_var', None)
        v = v.get() if v else None
        return None if (v is None or v == 'All host APIs') else v

    def _hostapi_changed(self, _=None):
        self._refresh_devices()

    def _refresh_devices(self):
        """Re-scan devices for the currently selected host API (or all of
        them) — called by the ⟳ button and whenever the Host API dropdown
        changes. Resets a selection that no longer exists in the new list
        rather than leaving a stale label showing."""
        ha = self._current_host_api()

        self.amp_inputs = list_inputs(ha)
        self.amp_in_box.configure(values=[l for _,l in self.amp_inputs])
        if self.amp_in_var.get() not in [l for _,l in self.amp_inputs]:
            self.amp_in_var.set(self.amp_inputs[0][1])

        self.t_inputs = self.amp_inputs
        self.t_dev_box.configure(values=[l for _,l in self.t_inputs])
        if self.t_dev_var.get() not in [l for _,l in self.t_inputs]:
            self.t_dev_var.set(self.t_inputs[0][1])
        self._tuner_dev_changed()

        self._input_changed()

    def _input_changed(self, _=None):
        """Rebuild the Output list. With a specific Host API selected both
        lists already come from that one API. Under "All host APIs" they
        don't, and a duplex stream can't span two APIs (PortAudio refuses
        it), so once a real input device is chosen only outputs on the same
        API are offered."""
        ha = self._current_host_api()
        outs = list_outputs(ha)
        if ha is None:
            in_dev = next((i for i, l in self.amp_inputs if l == self.amp_in_var.get()), None)
            if in_dev is not None:
                in_api = self._device_host_api(in_dev, True)
                same = [(i, l) for i, l in outs if self._device_host_api(i, False) == in_api]
                outs = same or outs
        self.amp_out_devs = outs
        self.amp_out_box.configure(values=[l for _, l in outs])
        if self.amp_out_var.get() not in [l for _, l in outs]:
            self.amp_out_var.set(outs[0][1])

    def _restore_saved_devices(self, s):
        """Audio device selections now persist across runs — but a saved
        device can easily be gone next launch (interface unplugged, USB
        re-enumerated under a new name), so each one is checked against
        what's actually available right now rather than trusted blindly.
        Anything missing falls back to System default (already every
        dropdown's own index-0 entry) with one warning naming exactly
        what wasn't found, instead of silently picking the wrong device
        or leaving a selection that won't resolve when the amp opens its
        stream."""
        saved_hostapi = s.get('hostapi')
        if saved_hostapi and saved_hostapi in self.hostapi_box['values']:
            self.hostapi_var.set(saved_hostapi)
        self._refresh_devices()   # populate the lists for the restored host API

        missing = []
        def _restore_one(var, saved_label, options):
            if not saved_label or saved_label == 'System default':
                return
            if saved_label in [l for _, l in options]:
                var.set(saved_label)
            else:
                missing.append(saved_label)
                var.set('System default')

        _restore_one(self.amp_in_var,  s.get('amp_input'),   self.amp_inputs)
        self._input_changed()   # outputs depend on the restored input's API
        _restore_one(self.amp_out_var, s.get('amp_output'),  self.amp_out_devs)
        _restore_one(self.t_dev_var,   s.get('tuner_input'), self.t_inputs)
        self._tuner_dev_changed()

        if missing:
            names = '\n'.join(f'  • {m}' for m in missing)
            self.after(300, lambda: messagebox.showwarning(
                'Audio device not found',
                "Couldn't find the previously selected device(s):\n"
                f"{names}\n\n"
                "Falling back to System default. If it's just temporarily "
                "unplugged, reconnect it and pick it again on the I/O & "
                "Levels tab."))

    def _tuner_dev_changed(self, _=None):
        lbl = self.t_dev_var.get()
        self.tuner.device = next((i for i,l in self.t_inputs if l==lbl), None)
        if self.tuner.running and not self.tuner.shared:
            self.tuner.stop()
            try: self.tuner.start()
            except Exception as e: messagebox.showerror('Mic error', str(e))

    def _set_in_gain(self, v):  self.amp.in_gain  = 10**(float(v)/20.0)
    def _set_out_gain(self, v): self.amp.out_gain = 10**(float(v)/20.0)
    def _set_master(self, v):   self.amp.master_gain = 10**(float(v)/20.0)

    def _match_level(self):
        """Measure the current sound offline (on a worker thread, so the UI
        and live audio keep running) and set Output Gain to hit the target."""
        data = self._gather_profile_dict('')
        self.match_btn.configure(state='disabled')
        self.match_lbl.configure(text='Measuring…', fg=ACCENT)
        box = []
        def work():
            try:
                box.append(measure_profile_level(data))
            except Exception as e:
                box.append(e)
        threading.Thread(target=work, daemon=True).start()
        def poll():
            if not box:
                self.after(100, poll); return
            self.match_btn.configure(state='normal')
            res = box[0]
            if isinstance(res, Exception):
                self.match_lbl.configure(text=f'Could not measure: {res}', fg=DIM); return
            rms_db, peak_db = res
            gain_db, note = suggest_out_gain_db(rms_db, peak_db)
            self.amp.out_gain = 10 ** (gain_db / 20.0)
            self._set_knob(self.out_gain_sl, self.out_gain_val, gain_db, f'{gain_db:+.1f} dB')
            self.match_lbl.configure(
                text=f'Measured {rms_db:.1f} dBFS RMS before Output Gain → set to {gain_db:+.1f} dB'
                     + (f'  ({note})' if note else ''), fg=FG)
        poll()
    def _set_gate(self, v):     self.amp.gate_thr = 10**(-float(v)/20.0)

    def _set_gate_mode(self):
        self.amp.gate_mode = 'smart' if self.gate_mode_var.get() == 'smart' else 'standard'
        self._gate_refresh_ui()

    def _gate_refresh_ui(self):
        """Show the Smart gate's extra controls only while Smart is selected."""
        if self.gate_mode_var.get() == 'smart':
            self.gate_smart_frame.pack(fill='x')
        else:
            self.gate_smart_frame.pack_forget()

    def _gate_widget_set(self, attr, value):
        """Move a Smart gate slider and its readout to a restored value without re-firing its callback."""
        sl, vv, fmt = self._gate_widgets[attr]
        self._set_knob(sl, vv, value, fmt(value))

    def _set_panic(self, v):
        """The one place that actually flips amp.panic — the footer
        button, the MIDI/keybind target, and anything else all funnel
        through here so the button's visual state can never end up out
        of sync with the real flag."""
        self.amp.panic = v
        self.panic_var.set(v)
        if hasattr(self, 'panic_btn'):
            self.panic_btn.configure(bg=(RED if v else BG_WELL),
                                      fg=(BG_WELL if v else RED))

    def _toggle_panic(self):
        self._set_panic(not self.panic_var.get())

    def _toggle_amp(self):
        if self.amp.running:
            if self._rec is not None:
                self._rec_stop()          # finish the take before its audio source goes away
            self.amp.stop()
            self.amp_btn.configure(text='▶  START AMP')
            self.say('Amp stopped.')
        else:
            if sd is None:
                messagebox.showerror('No audio', 'PortAudio not available.')
                return
            in_lbl  = self.amp_in_var.get()
            out_lbl = self.amp_out_var.get()
            in_dev  = next((i for i,l in self.amp_inputs      if l==in_lbl),  None)
            out_dev = next((i for i,l in self.amp_out_devs    if l==out_lbl), None)
            # WASAPI shared mode can auto-convert sample rate/channels, so a
            # device whose system-configured rate isn't 44100 (e.g. an audio
            # interface set to 176400 Hz in Windows) still opens — fixes
            # PaErrorCode -9997 "Invalid sample rate" with no change to the
            # DSP pipeline, which stays at SAMPLE_RATE throughout. Resolved
            # per actual device rather than the Host API dropdown, because
            # "System default" (device=None) is PortAudio's own default and
            # may not be a WASAPI device at all regardless of that filter.
            in_api  = self._device_host_api(in_dev,  True)
            out_api = self._device_host_api(out_dev, False)
            if in_api and out_api and in_api != out_api:
                messagebox.showerror('Input and output use different audio APIs',
                    f'The input is on {in_api} but the output is on {out_api}, and a '
                    "single stream can't span two audio APIs.\n\nSet Host API to one "
                    '(Windows WASAPI is a good default) and pick both devices from it.')
                return
            in_extra  = sd.WasapiSettings(auto_convert=True) if self._device_host_api(in_dev,  True)  == 'Windows WASAPI' else None
            out_extra = sd.WasapiSettings(auto_convert=True) if self._device_host_api(out_dev, False) == 'Windows WASAPI' else None
            extra = (in_extra, out_extra) if (in_extra or out_extra) else None
            try:
                self.amp.start(in_dev, out_dev, blocksize=int(self.bs_var.get()),
                                extra_settings=extra)
            except Exception as e:
                messagebox.showerror('Amp error', self._amp_error_text(e)); return
            self.amp_btn.configure(text='■  STOP AMP')
            self.say('Amp started.', 'ok')

    def _device_host_api(self, dev_idx, is_input):
        """Host API name PortAudio will actually use for this device selector.
        None ("System default") resolves through sd.default.device, since
        that's PortAudio's own default pick and is not guaranteed to match
        whatever this tab's Host API filter currently shows."""
        if sd is None: return None
        try:
            if dev_idx is None:
                pair = sd.default.device
                dev_idx = pair[0] if is_input else pair[1]
            info = sd.query_devices(dev_idx)
            return sd.query_hostapis()[info['hostapi']]['name']
        except Exception:
            return None

    def _amp_error_text(self, e):
        msg = str(e)
        if 'Invalid sample rate' in msg or '-9997' in msg:
            msg += ('\n\nThis device doesn\'t support 44100 Hz directly. Try setting '
                    'Host API to "Windows WASAPI" on this tab (it can convert the '
                    'rate automatically), or pick a different input/output device.')
        return msg

    def _poll_amp(self):
        if self.amp.running:
            lat = ''
            if self.amp.stream:
                try:
                    li, lo = self.amp.stream.latency
                    lat = f'  {li*1000:.0f}ms in / {lo*1000:.0f}ms out'
                    api = self._device_host_api(self.amp.stream.device[0], True)
                    if api: lat += f'  [{api.replace("Windows ", "")}]'
                except: pass
            xr  = self.amp.xruns
            col = '#ffd166' if xr else ACCENT
            self.amp_stat.configure(
                text=f'Running{lat}' + (f'  ⚠ {xr} xruns' if xr else ''),
                fg=col)
        else:
            self.amp_stat.configure(text='Stopped', fg=DIM)
        self.after(500, self._poll_amp)

    # ── TAB 2: Signal Chain ───────────────────────────────────

    def _build_amp_page(self, page):
        """The Amp tile's page: the NAM model and the cabinet IRs (the EQ has its own tile and page, right after the amp)."""
        # ── NAM ──────────────────────────────────────────────
        nam_sec = self._pcard(page, 'NAM amp model  (.nam, WaveNet)')
        nam_row = tk.Frame(nam_sec, bg=PANEL); nam_row.pack(fill='x', padx=10, pady=6)
        self.nam_lbl = tk.Label(nam_row, text='No file loaded', bg=PANEL, fg=DIM,
                                 font=(FF,11), width=36, anchor='w')
        self.nam_lbl.pack(side='left')
        ttk.Button(nam_row, text='Load .nam…', command=self._load_nam).pack(side='left', padx=4)
        ttk.Button(nam_row, text='Clear',      command=self._clear_nam).pack(side='left', padx=4)
        get_nam = tk.Label(nam_row, text='Get free .nam models ↗', bg=PANEL, fg=ACCENT,
                           font=(FF,10,'underline'), cursor='hand2')
        get_nam.pack(side='left', padx=8)
        get_nam.bind('<Button-1>', lambda e: __import__('webbrowser').open('https://tonehunt.org'))
        self.nam_on_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(nam_row, text='Enabled', variable=self.nam_on_var,
                        command=lambda: setattr(self.amp, 'nam_on', self.nam_on_var.get())
                        ).pack(side='left', padx=10)
        self.nam_info = tk.Label(nam_sec, text='', bg=PANEL, fg=DIM, font=(FF,9))
        self.nam_info.pack(anchor='w', padx=10, pady=(0,4))

        # ── 5-band EQ ────────────────────────────────────────
        # Horizontal row of vertical faders, like a hardware graphic EQ
        # pedal, rather than the old stacked horizontal-slider rows —
        # easier to eyeball the overall curve at a glance.
        eq_sec = self._pcard(self._static_pages['eq'], '5-band EQ')
        eq_hdr = tk.Frame(eq_sec, bg=PANEL); eq_hdr.pack(fill='x', padx=10, pady=(4,0))
        self.eq_on_var = tk.BooleanVar(value=True)
        self.eq_on_var.trace_add('write', lambda *_a: self._lpd8_refresh_leds())
        ttk.Checkbutton(eq_hdr, text='EQ Enabled', variable=self.eq_on_var,
                        command=lambda: setattr(self.amp, 'eq_on', self.eq_on_var.get())
                        ).pack(side='left')
        ttk.Button(eq_hdr, text='Reset all', command=self._eq_reset).pack(side='left', padx=12)

        fader_row = tk.Frame(eq_sec, bg=PANEL); fader_row.pack(padx=10, pady=(10,12))

        def _fader(parent, label, lo, hi, default, cb, fg=FG):
            col = tk.Frame(parent, bg=PANEL); col.pack(side='left', padx=10)
            tk.Label(col, text=label, bg=PANEL, fg=fg, font=(FF,9),
                     width=8, anchor='center').pack()
            val_var = tk.StringVar(value=f'{default:+.0f} dB')
            def _cmd(v):
                fv = float(v)
                val_var.set(f'{fv:+.0f} dB')
                cb(fv)
            # from_=hi, to=lo so the slider reads top=boost/bottom=cut,
            # matching a real fader instead of ttk's default top=from_.
            sl = self._scale(col, hi, lo, _cmd, default, length=140,
                              orient='vertical')
            sl.pack(pady=6)
            tk.Label(col, textvariable=val_var, bg=PANEL, fg=DIM,
                     font=(FF,9), width=8, anchor='center').pack()
            return sl, val_var

        self.eq_sliders = []
        self.eq_val_vars = []
        eq_bands = [('100 Hz', 0), ('400 Hz', 1), ('1 kHz', 2), ('2.5 kHz', 3), ('6 kHz', 4)]
        for freq_str, idx in eq_bands:
            sl, val_var = _fader(
                fader_row, freq_str, -15, 15, 0,
                lambda fv, i=idx: self._eq_band_changed(i, fv))
            self.eq_sliders.append(sl)
            self.eq_val_vars.append(val_var)

        tk.Frame(fader_row, bg='#2c333b', width=1).pack(side='left', fill='y', padx=8)

        self.eq_level_sl, self.eq_level_val = _fader(
            fader_row, 'Level', -15, 15, 0, self._set_eq_level, fg=ACCENT)

    # ── tone profiles ──────────────────────────────────────────

        # ── IR slots ─────────────────────────────────────────
        ir_sec = self._pcard(page, 'Cabinet IRs  (up to 5 slots, A/B between any two)')
        self.ir_active_var = tk.IntVar(value=-1)
        self.ir_ab_a = tk.IntVar(value=-1)
        self.ir_ab_b = tk.IntVar(value=-1)

        self.ir_slot_rows = []
        for i in range(MAX_IR_SLOTS):
            row = tk.Frame(ir_sec, bg=PANEL); row.pack(fill='x', padx=8, pady=3)

            # select radio
            rb = tk.Radiobutton(row, variable=self.ir_active_var, value=i,
                                bg=PANEL, fg=FG, selectcolor='#2a3540',
                                activebackground=PANEL,
                                command=lambda idx=i: self._select_ir(idx))
            rb.pack(side='left')

            # user label
            ent = ttk.Entry(row, textvariable=self.ir_label_vars[i], width=14,
                            font=(FF,10))
            ent.pack(side='left', padx=(2,6))

            # file name
            lbl = tk.Label(row, text='(empty)', bg=PANEL, fg=DIM,
                           font=(FF,10), width=28, anchor='w')
            lbl.pack(side='left')

            # A / B buttons
            tk.Label(row, text='A/B:', bg=PANEL, fg=DIM, font=(FF,9)).pack(side='left', padx=(8,2))
            ab_a = tk.Button(row, text='A', width=2, font=(FF,9,'bold'),
                             bg='#1e252d', fg=FG, relief='flat',
                             command=lambda idx=i: self._set_ab('a', idx))
            ab_a.pack(side='left', padx=1)
            ab_b = tk.Button(row, text='B', width=2, font=(FF,9,'bold'),
                             bg='#1e252d', fg=FG, relief='flat',
                             command=lambda idx=i: self._set_ab('b', idx))
            ab_b.pack(side='left', padx=1)

            ttk.Button(row, text='Load…', command=lambda idx=i: self._load_ir(idx)).pack(side='left', padx=6)
            ttk.Button(row, text='✕',     command=lambda idx=i: self._clear_ir(idx)).pack(side='left', padx=2)

            self.ir_slot_rows.append({'lbl': lbl, 'ab_a': ab_a, 'ab_b': ab_b})

        # bypass + A/B toggle row
        bypass_row = tk.Frame(ir_sec, bg=PANEL); bypass_row.pack(fill='x', padx=8, pady=6)
        tk.Radiobutton(bypass_row, text='Bypass IR', variable=self.ir_active_var,
                       value=-1, bg=PANEL, fg=FG, selectcolor='#2a3540',
                       activebackground=PANEL,
                       command=lambda: setattr(self.amp, 'ir_active', -1)
                       ).pack(side='left', padx=(0,16))
        self.ab_btn = ttk.Button(bypass_row, text='⇄  Toggle A/B',
                                  command=self._toggle_ab)
        self.ab_btn.pack(side='left', padx=4)
        self.ab_lbl = tk.Label(bypass_row, text='A: —   B: —', bg=PANEL, fg=DIM,
                                font=(FF,10))
        self.ab_lbl.pack(side='left', padx=10)

        # Blend — runs A's and B's convolutions simultaneously and mixes
        # them at an adjustable ratio, instead of only ever hearing
        # whichever one ir_active/Toggle A/B currently points at. Reuses
        # the same A/B slot assignment above rather than a separate pair
        # of pickers, so setting A/B once covers both toggling and
        # blending. Independent of ir_active: while enabled it overrides
        # whatever radio button is selected, same as flipping a real
        # blend pedal's footswitch.
        blend_row = tk.Frame(ir_sec, bg=PANEL); blend_row.pack(fill='x', padx=8, pady=(0,8))
        self.ir_blend_on_var = tk.BooleanVar(value=False)
        self.ir_blend_on_var.trace_add('write', lambda *_a: self._lpd8_refresh_leds())
        ttk.Checkbutton(blend_row, text='Blend A/B', variable=self.ir_blend_on_var,
                        command=self._toggle_ir_blend).pack(side='left')
        self.ir_blend_sl = self._scale(blend_row, 0, 100, self._set_ir_blend, 50.0, length=200)
        self.ir_blend_sl.pack(side='left', padx=8)
        self.ir_blend_lbl = tk.StringVar(value='50% A / 50% B')
        tk.Label(blend_row, textvariable=self.ir_blend_lbl, bg=PANEL, fg=DIM,
                 font=(FF,10), width=16).pack(side='left')

    def _gather_profile_dict(self, name):
        """Collect everything that makes up 'a particular sound' into a
        plain, JSON-able dict: NAM/IR paths (not the audio data itself —
        loaded fresh from disk on the other end, same as session restore),
        the whole pedal chain (via PEDAL_PROFILE_FIELDS, so adding a new
        pedal field later only means adding it to that list), EQ, noise
        gate, input/output gain, hum filter, and the guitar tuning preset."""
        amp = self.amp
        return {
            'solotone_profile': PROFILE_FORMAT_VERSION,
            'name':          name,
            'notes':         self.profile_notes.get('1.0', 'end-1c').strip(),
            'nam_path':      self._current_nam_path,
            'ir_paths':      list(self._current_ir_paths),
            'ir_active':     amp.ir_active,
            'ir_labels':     [v.get() for v in self.ir_label_vars],
            'eq_on':         amp.eq_on,
            'eq_band_gains': [b['gain'] for b in amp.eq.bands],
            'eq_level':      amp.eq.level_db,
            'gate_threshold': amp.gate_thr,
            'gate_mode':     amp.gate_mode,
            'gate_range':    amp.gate_range,
            'gate_release':  amp.gate_release,
            'gate_hold':     amp.gate_hold,
            'gate_hush':     amp.gate_hush,
            'in_gain':       amp.in_gain,
            'out_gain':      amp.out_gain,
            'hum_on':        amp.hum.on,
            'hum_base_hz':   amp.hum.base,
            'pedals':        {f: getattr(amp.pedals, f) for f in PEDAL_PROFILE_FIELDS},
            'scenes':        self._scene_dict(),
            'tuning':        self.tuning_var.get(),
            # Only the pedal-related slice of the live MIDI map — which
            # knob/pad drives which pedal is part of "this particular
            # sound" the same way the pedal chain itself is, so it
            # travels with the profile. Non-pedal targets (transport,
            # EQ/amp) are physical-controller wiring, not part of the
            # sound, and stay governed by the global MIDI mapping file
            # instead — see _apply_profile.
            'midi_mappings': {f'{k[0]}:{k[1]}': v for k, v in self.midi_mappings.items()
                               if MIDI_TARGETS_BY_ID.get(v, {}).get('category') == 'Pedals'},
        }

    def _set_knob(self, slider, val_var, raw_value, text):
        """Move a _knob_row/_scale-backed slider and its label to match a
        restored value, without re-triggering its own change callback
        (which would just set the exact same value again, but the
        self._updating guard keeps that from ever depending on it)."""
        self._updating = True
        slider.set(raw_value)
        self._updating = False
        val_var.set(text)

    def _apply_eq_state(self, data):
        """The EQ part of a profile or a scene: on/off, the five bands and the level (keys it lacks are left alone)."""
        amp = self.amp
        if 'eq_on' in data:
            amp.eq_on = bool(data['eq_on'])
            self.eq_on_var.set(amp.eq_on)
        if 'eq_band_gains' in data:
            for i, g in enumerate(data['eq_band_gains'][:len(self.eq_sliders)]):
                with amp.lock: amp.eq.set_gain(i, float(g))
                self._set_knob(self.eq_sliders[i], self.eq_val_vars[i],
                                float(g), f'{float(g):+.0f} dB')
        if 'eq_level' in data:
            g = float(data['eq_level'])
            with amp.lock: amp.eq.set_level(g)
            self._set_knob(self.eq_level_sl, self.eq_level_val, g, f'{g:+.0f} dB')

    def _apply_gain_state(self, data):
        """The input and output gain of a profile or a scene."""
        amp = self.amp
        if 'in_gain' in data:
            amp.in_gain = float(data['in_gain'])
            v = 20.0 * math.log10(max(1e-9, amp.in_gain))
            self._set_knob(self.in_gain_sl, self.in_gain_val, v, f'{v:+.1f} dB')
        if 'out_gain' in data:
            amp.out_gain = float(data['out_gain'])
            v = 20.0 * math.log10(max(1e-9, amp.out_gain))
            self._set_knob(self.out_gain_sl, self.out_gain_val, v, f'{v:+.1f} dB')

    # ── scenes: four variations of the loaded profile ────────
    # A scene keeps which pedals are on and every pedal setting, the EQ and the input/output gain (SCENE_PEDAL_FIELDS).
    # The profile's own top-level values are always the active scene, so a profile saved before scenes existed is just
    # "scene A" and a player who ignores scenes sees no change. Scenes live in memory while you play and are written
    # with the profile (Save…). An empty scene starts as a copy of the one you are on, the way UltraRig does it.

    def _scene_reset(self):
        self._scenes = [None] * SCENE_COUNT
        self._scene_names = [''] * SCENE_COUNT
        self._scene_active = 0

    def _scene_snapshot(self):
        amp = self.amp
        return {
            'pedals':        {f: getattr(amp.pedals, f) for f in SCENE_PEDAL_FIELDS},
            'eq_on':         amp.eq_on,
            'eq_band_gains': [b['gain'] for b in amp.eq.bands],
            'eq_level':      amp.eq.level_db,
            'in_gain':       amp.in_gain,
            'out_gain':      amp.out_gain,
        }

    def _scene_capture(self):
        """Write what is on the pedals right now into the active scene's slot."""
        self._scenes[self._scene_active] = self._scene_snapshot()

    def _scene_dict(self):
        self._scene_capture()
        return {'active': self._scene_active, 'names': list(self._scene_names), 'slots': copy.deepcopy(self._scenes)}

    def _scenes_from_profile(self, data):
        """Read a profile's scenes block (the profile's own values were just applied, and are the active scene). A
        profile without one, or with a damaged one, gets a single scene A."""
        self._scene_reset()
        blk = data.get('scenes')
        if isinstance(blk, dict):
            slots, names = blk.get('slots'), blk.get('names')
            if isinstance(slots, list):
                for i, sn in enumerate(slots[:SCENE_COUNT]):
                    if isinstance(sn, dict) and isinstance(sn.get('pedals'), dict):
                        self._scenes[i] = sn
            if isinstance(names, list):
                for i, nm in enumerate(names[:SCENE_COUNT]):
                    if isinstance(nm, str):
                        self._scene_names[i] = nm[:15]
            act = blk.get('active')
            if isinstance(act, int) and 0 <= act < SCENE_COUNT:
                self._scene_active = act
        self._scene_capture()
        self._scene_refresh_ui()

    def _scene_label(self, i):
        return SCENE_LETTERS[i] + (f' · {self._scene_names[i]}' if self._scene_names[i] else '')

    def _scene_select(self, i):
        """Switch to scene i. What you changed in the scene you are leaving is kept; an empty scene starts as a copy."""
        if not 0 <= i < SCENE_COUNT or i == self._scene_active:
            return
        _trail(f'scene {SCENE_LETTERS[self._scene_active]} -> {SCENE_LETTERS[i]}')
        self._scene_capture()
        if self._scenes[i] is None:
            self._scenes[i] = copy.deepcopy(self._scenes[self._scene_active])
        else:
            self._scene_apply(self._scenes[i])
        self._scene_active = i
        self._scene_refresh_ui()

    def _scene_step(self, delta):
        self._scene_select((self._scene_active + delta) % SCENE_COUNT)

    def _scene_apply(self, snap):
        """Put a scene's values on the pedals. Switching a pedal on or off, or moving a slider, updates the open controls
        in place (fast enough to do with a foot); a change to a mode or a choice rebuilds the pedal pages once (about a
        second), since those controls need their whole page redrawn."""
        p = self.amp.pedals
        values = snap.get('pedals', {})
        light, heavy = [], False
        for f in SCENE_PEDAL_FIELDS:
            new = values.get(f, PEDAL_FACTORY_VALUES[f])
            if getattr(p, f) == new:
                continue
            entry = self._pedal_widgets.get(f)
            if f.endswith('_on') and f[:-3] in self._pedal_on_vars:
                light.append((f, new, None))
            elif entry is not None and entry['kind'] == 'slider':
                light.append((f, new, entry))
            else:
                heavy = True
                setattr(p, f, new)
        for f, new, entry in light:
            if entry is None:
                self._set_pedal_on(f[:-3], bool(new))
            else:
                setattr(p, f, new)
                self._pedal_widget_sync(f, new)
        if heavy:
            self._rebuild_pedals_ui()
        self._apply_eq_state(snap)
        self._apply_gain_state(snap)

    def _scene_refresh_ui(self):
        btns = getattr(self, '_scene_btns', None)
        if not btns:
            return
        for i, b in enumerate(btns):
            state = 'active' if i == self._scene_active else ('full' if self._scenes[i] is not None else 'empty')
            fg = ACCENT_DARK if state == 'active' else (FG if state == 'full' else DIM)
            try:
                if HAS_PIL:
                    key = (state, ACCENT, BG, PANEL)
                    ph = self._scene_imgs.get(key)
                    if ph is None:
                        fill, outline = {'active': (ACCENT, _scale_color(ACCENT, 0.6)), 'full': ('#2a343d', '#4a5a66'),
                                         'empty': (PANEL, '#33404a')}[state]
                        ph = ImageTk.PhotoImage(_button_asset_image((30, 24), 8, fill, outline, PANEL, 1))
                        self._scene_imgs[key] = ph
                        _UI_IMAGE_REFS.append(ph)
                    b.configure(image=ph, width=30, height=24, fg=fg)
                else:
                    b.configure(fg=fg, bg=(ACCENT if state == 'active' else PANEL))
            except tk.TclError:
                pass

    def _scene_menu(self, event, i):
        m = tk.Menu(self, tearoff=0)
        m.add_command(label=f'Rename scene {SCENE_LETTERS[i]}…', command=lambda: self._scene_rename(i))
        m.add_command(label=f'Clear scene {SCENE_LETTERS[i]}', command=lambda: self._scene_clear(i),
                      state=('disabled' if i == self._scene_active or self._scenes[i] is None else 'normal'))
        try:
            m.tk_popup(event.x_root, event.y_root)
        finally:
            m.grab_release()

    def _scene_rename(self, i):
        name = simpledialog.askstring('Scene name', f'Name for scene {SCENE_LETTERS[i]} (up to 15 characters, empty for none):',
                                      initialvalue=self._scene_names[i], parent=self)
        if name is not None:
            self._scene_names[i] = name.strip()[:15]
            self._scene_refresh_ui()

    def _scene_clear(self, i):
        if i != self._scene_active:
            self._scenes[i] = None
            self._scene_names[i] = ''
            self._scene_refresh_ui()

    # ── AI tone building ─────────────────────────────────────
    # Describe a sound in words; get pedal settings and up to four scenes. Two routes: Claude with the player's own API key,
    # or "copy the prompt, paste the answer" with any chat AI. Either way the answer goes through ai_tone.clean() (every value
    # clamped to its range, unknown fields dropped) before it touches the rig, and one click undoes it. Only the description,
    # the rig's file names and the pedal settings' names and ranges are ever sent: no audio.

    AI_KEY_FILE = pathlib.Path.home() / '.solotone_ai.json'
    _AI_NAMES = {'comp': 'Compressor', 'wah': 'Wah', 'pitch': 'Pitch', 'fuzz': 'Fuzz', 'dist': 'Distortion', 'od': 'Overdrive',
                 'phaser': 'Phaser', 'chorus': 'Chorus', 'tremolo': 'Tremolo', 'rotary': 'Rotary', 'delay': 'Delay',
                 'reverb': 'Reverb'}

    def _ai_spec(self):
        return ai_tone.spec_from_widgets(self._pedal_widgets, PEDAL_FACTORY_VALUES, PEDAL_PROFILE_FIELDS)

    def _ai_context(self):
        nam = pathlib.Path(self._current_nam_path).stem if self._current_nam_path else 'none loaded (clean DI sound)'
        irs = [pathlib.Path(p).stem for p in self._current_ir_paths if p]
        return 'Amp capture: %s. Cab IR: %s.' % (nam, ', '.join(irs) if irs else 'none')

    def _ai_load_key(self):
        try:
            d = json.loads(self.AI_KEY_FILE.read_text(encoding='utf-8'))
            return str(d.get('key', '')), str(d.get('model', '')), True
        except (OSError, ValueError):
            pass
        return os.environ.get('ANTHROPIC_API_KEY', ''), '', False

    def _ai_save_key(self, key, model, remember):
        try:
            if remember and key:
                self.AI_KEY_FILE.write_text(json.dumps({'key': key, 'model': model}), encoding='utf-8')
                try:
                    os.chmod(self.AI_KEY_FILE, 0o600)
                except OSError:
                    pass
            elif self.AI_KEY_FILE.exists():
                self.AI_KEY_FILE.unlink()
        except OSError:
            pass

    def _ai_scene_lines(self, ans):
        lines = []
        for i, sc in enumerate(ans['scenes']):
            on = [self._AI_NAMES[c] for c in ai_tone.PEDALS if sc['pedals'].get(c + '_on')]
            extra = []
            if sc['in_gain_db'] is not None:
                extra.append('input %+.1f dB' % sc['in_gain_db'])
            if sc['eq_bands_db'] is not None:
                extra.append('EQ ' + ' '.join('%+.0f' % b for b in sc['eq_bands_db']))
            lines.append('%s · %s: %s%s' % (SCENE_LETTERS[i], sc['name'] or '(unnamed)', ', '.join(on) or 'no pedals',
                                           ('   (' + '; '.join(extra) + ')') if extra else ''))
        return lines

    def _ai_apply(self, ans):
        """Put an answer (already cleaned) on the rig as scenes. The scenes it replaces are kept for Undo."""
        self._scene_capture()
        self._ai_undo = self._scene_dict()
        cur = self._scene_snapshot()
        slots, names = [None] * SCENE_COUNT, [''] * SCENE_COUNT
        for i, sc in enumerate(ans['scenes'][:SCENE_COUNT]):
            snap = {'pedals': dict(sc['pedals']), 'eq_on': True if sc['eq_bands_db'] is not None else cur['eq_on'],
                    'eq_band_gains': list(sc['eq_bands_db']) if sc['eq_bands_db'] is not None else list(cur['eq_band_gains']),
                    'eq_level': cur['eq_level'],
                    'in_gain': 10 ** (sc['in_gain_db'] / 20.0) if sc['in_gain_db'] is not None else cur['in_gain'],
                    'out_gain': 10 ** (sc['out_gain_db'] / 20.0) if sc['out_gain_db'] is not None else cur['out_gain']}
            slots[i], names[i] = snap, sc['name']
        self._scenes, self._scene_names, self._scene_active = slots, names, 0
        self._scene_apply(slots[0])
        self._scene_refresh_ui()

    def _ai_restore(self):
        d = getattr(self, '_ai_undo', None)
        if not d:
            return False
        self._scenes, self._scene_names = copy.deepcopy(d['slots']), list(d['names'])
        self._scene_active = d['active']
        self._scene_apply(self._scenes[self._scene_active])
        self._scene_refresh_ui()
        self._ai_undo = None
        return True

    def _ai_open(self):
        win = getattr(self, '_ai_win', None)
        try:
            if win is not None and win.winfo_exists():
                win.lift()
                win.focus_force()
                return
        except tk.TclError:
            pass
        win = self._ai_win = tk.Toplevel(self)
        win.title('AI tone')
        win.configure(bg=BG)
        win.geometry('660x840')
        win.transient(self)
        pad = dict(padx=14)

        def head(text, top=10):
            tk.Label(win, text=text, bg=BG, fg=ACCENT, font=(FF, 10, 'bold'), anchor='w').pack(fill='x', pady=(top, 2), **pad)

        def note(text):
            tk.Label(win, text=text, bg=BG, fg=DIM, font=(FF, 8), anchor='w', justify='left', wraplength=600).pack(fill='x', **pad)

        head('Describe the sound', 12)
        want = tk.Text(win, height=3, bg=PANEL, fg=FG, insertbackground=FG, font=(FF, 10), wrap='word', bd=0, padx=6, pady=6)
        want.pack(fill='x', **pad)
        want.insert('1.0', 'Gilmour-style singing lead: sustaining, a little compressed, long delay and a lush plate reverb')
        nscene = tk.IntVar(value=1)
        row = tk.Frame(win, bg=BG)
        row.pack(fill='x', pady=(4, 0), **pad)
        for v, t in [(1, 'One sound'), (4, 'Four scenes (A to D)')]:
            tk.Radiobutton(row, text=t, variable=nscene, value=v, bg=BG, fg=FG, selectcolor='#2a3540', activebackground=BG,
                           font=(FF, 9)).pack(side='left', padx=(0, 12))
        note('Your amp capture and cab stay as they are; this builds the pedals, the EQ and the gain around them.')

        status = tk.Label(win, text='', bg=BG, fg=DIM, font=(FF, 9), anchor='w', justify='left', wraplength=600)
        pending = {'ans': None}
        out = tk.Text(win, height=8, bg=PANEL, fg=FG, font=(FF, 9), wrap='word', bd=0, padx=6, pady=6, state='disabled')

        def say(t, bad=False):
            status.configure(text=t, fg=RED if bad else DIM)

        def show(ans, notes):
            pending['ans'] = ans
            txt = [ans['summary'], ''] + self._ai_scene_lines(ans)
            if notes:
                txt += ['', 'Adjusted:'] + ['  ' + n for n in notes[:12]]
            out.configure(state='normal')
            out.delete('1.0', 'end')
            out.insert('1.0', '\n'.join(txt))
            out.configure(state='disabled')
            apply_btn.configure(state='normal')
            say('Ready. Apply puts it on the rig (Undo brings the old scenes back).')

        def request_text():
            t = want.get('1.0', 'end').strip()
            if not t:
                say('Describe the sound first.', bad=True)
            return t

        # route 2: any chat AI
        head('Use any chat AI (free, no key)', 14)
        note('Copy the prompt, paste it into Claude.ai, ChatGPT, Gemini or any chat you already use, then paste its answer below. '
             'No account with this program, nothing extra to pay.')

        def copy_prompt():
            req = request_text()
            if not req:
                return
            text = ai_tone.build_prompt(req, self._ai_spec(), self._ai_context(), nscene.get())
            self.clipboard_clear()
            self.clipboard_append(text)
            say('Prompt copied (%d characters). Paste it into your AI, then paste its answer below.' % len(text))
        ttk.Button(win, text='Copy prompt', command=copy_prompt).pack(anchor='w', pady=(2, 4), **pad)
        paste = tk.Text(win, height=3, bg=PANEL, fg=FG, insertbackground=FG, font=(FF, 9), wrap='char', bd=0, padx=6, pady=6)
        paste.pack(fill='x', **pad)

        def use_pasted():
            try:
                spec = self._ai_spec()
                show(*ai_tone.clean(ai_tone.parse_reply(paste.get('1.0', 'end')), spec))
            except ValueError as e:
                say(str(e), bad=True)
        ttk.Button(win, text='Use pasted answer', command=use_pasted).pack(anchor='w', pady=(4, 0), **pad)

        # route 1: Claude
        head('Advanced: ask Claude directly (API key, billed separately)', 14)
        key0, model0, remembered = self._ai_load_key()
        kv, mv, rv = tk.StringVar(value=key0), tk.StringVar(value=model0 or ai_tone.DEFAULT_MODEL), tk.BooleanVar(value=remembered)
        r1 = tk.Frame(win, bg=BG)
        r1.pack(fill='x', **pad)
        tk.Label(r1, text='API key', bg=BG, fg=FG, font=(FF, 9), width=9, anchor='w').pack(side='left')
        tk.Entry(r1, textvariable=kv, show='•', bg=PANEL, fg=FG, insertbackground=FG, bd=0, font=(FF, 9)).pack(
            side='left', fill='x', expand=True, ipady=3)
        r2 = tk.Frame(win, bg=BG)
        r2.pack(fill='x', pady=(3, 0), **pad)
        tk.Label(r2, text='Model', bg=BG, fg=FG, font=(FF, 9), width=9, anchor='w').pack(side='left')
        tk.Entry(r2, textvariable=mv, bg=PANEL, fg=FG, insertbackground=FG, bd=0, font=(FF, 9), width=24).pack(side='left', ipady=3)
        tk.Checkbutton(r2, text='Remember the key on this computer', variable=rv, bg=BG, fg=FG, selectcolor='#2a3540',
                       activebackground=BG, font=(FF, 9)).pack(side='left', padx=12)
        note('This uses the Anthropic API, which is billed per use to an Anthropic Console account and is separate from any Claude '
             'subscription. It is optional: the chat route above does the same thing for free. Your key is sent only to '
             'api.anthropic.com. If you tick "Remember", it is saved as plain text in your user folder (.solotone_ai.json); '
             'untick it to delete that file. Only your description, the amp and cab file names and the pedal settings names '
             'and ranges are sent, never audio. The default model is the smallest and cheapest; a larger one may choose better.')
        q = queue.Queue()

        def ask():
            req = request_text()
            if not req:
                return
            key = kv.get().strip()
            self._ai_save_key(key, mv.get().strip(), rv.get())
            ask_btn.configure(state='disabled')
            apply_btn.configure(state='disabled')
            say('Asking Claude…')
            spec, ctx, n, model = self._ai_spec(), self._ai_context(), nscene.get(), mv.get().strip()

            def work():
                try:
                    q.put(('ok', ai_tone.clean(ai_tone.ask_claude(key, req, spec, ctx, n, model), spec)))
                except (ai_tone.AIError, ValueError) as e:
                    q.put(('err', str(e)))
                except Exception as e:
                    q.put(('err', 'Unexpected problem: %s' % e))
            threading.Thread(target=work, daemon=True).start()

        def poll():
            try:
                if not win.winfo_exists():
                    return
                try:
                    kind, val = q.get_nowait()
                except queue.Empty:
                    win.after(150, poll)
                    return
                ask_btn.configure(state='normal')
                if kind == 'ok':
                    show(*val)
                else:
                    say(val, bad=True)
                win.after(150, poll)
            except tk.TclError:
                pass
        ask_btn = ttk.Button(win, text='Ask Claude', command=ask)
        ask_btn.pack(anchor='w', pady=(6, 0), **pad)

        # the result
        head('Result', 14)
        status.pack(fill='x', **pad)
        out.pack(fill='x', pady=(4, 0), **pad)
        brow = tk.Frame(win, bg=BG)
        brow.pack(fill='x', pady=(6, 0), **pad)

        def do_apply():
            ans = pending['ans']
            if not ans:
                return
            try:
                self._ai_apply(ans)
            except Exception as e:
                say('Could not apply it: %s' % e, bad=True)
                return
            undo_btn.configure(state='normal')
            say('Applied: %d scene(s) on the rig. Switch scenes with A to D at the top.' % len(ans['scenes']))
        apply_btn = ttk.Button(brow, text='Apply to rig', command=do_apply, state='disabled')
        apply_btn.pack(side='left')

        def do_undo():
            if self._ai_restore():
                undo_btn.configure(state='disabled')
                say('Undone: your previous scenes are back.')
        undo_btn = ttk.Button(brow, text='Undo', command=do_undo, state='normal' if getattr(self, '_ai_undo', None) else 'disabled')
        undo_btn.pack(side='left', padx=8)
        ttk.Button(brow, text='Close', command=win.destroy).pack(side='right')
        win.after(150, poll)

    def _apply_profile(self, data, path):
        """Apply a loaded profile dict to the app. A profile is a whole
        sound, not a patch, so NAM/every IR slot is cleared first rather
        than merged with whatever was loaded before it."""
        amp = self.amp
        missing = []

        # While live, a different profile is sent to the pedal (live mode restarts by itself); the pedal never goes back to
        # its own preset in between, which could be much louder.
        if getattr(self, '_live_state', 'off') in ('live', 'starting'):
            self._live_stop(restart=True)          # stay live: the new profile is sent as soon as this one is applied
            self._live_say('New profile: sending it to the pedal…')

        self._clear_nam()
        for idx in range(MAX_IR_SLOTS):
            self._clear_ir(idx)

        nam_path = data.get('nam_path')
        if nam_path:
            if pathlib.Path(nam_path).exists():
                self._load_nam_from_path(nam_path, silent=True)
            else:
                missing.append(f'NAM: {nam_path}')

        ir_paths = data.get('ir_paths', [None] * MAX_IR_SLOTS)
        for idx, ir_path in enumerate(ir_paths[:MAX_IR_SLOTS]):
            if ir_path:
                if pathlib.Path(ir_path).exists():
                    self._load_ir_from_path(idx, ir_path, silent=True)
                else:
                    missing.append(f'IR slot {idx+1}: {ir_path}')

        if 'ir_labels' in data:
            for i, lbl in enumerate(data['ir_labels'][:MAX_IR_SLOTS]):
                self.ir_label_vars[i].set(lbl)

        ir_active = data.get('ir_active', -1)
        if isinstance(ir_active, int) and -1 <= ir_active < MAX_IR_SLOTS:
            amp.ir_active = ir_active
            self.ir_active_var.set(ir_active)

        self._apply_eq_state(data)

        if 'gate_threshold' in data:
            thr = max(1e-9, float(data['gate_threshold']))
            amp.gate_thr = thr
            v = -20.0 * math.log10(thr)
            self._set_knob(self.gate_sl, self.gate_val, v, f'{-v:.0f} dBFS')

        # Smart-gate settings. A profile saved before the Smart mode existed has none of these keys and
        # gets the standard gate, which is what it always used.
        amp.gate_mode = 'smart' if data.get('gate_mode') == 'smart' else 'standard'
        self.gate_mode_var.set(amp.gate_mode)
        for key, attr, lo, hi, default in (('gate_range', 'gate_range', 6.0, 90.0, SMART_GATE_RANGE_DB),
                                           ('gate_release', 'gate_release', 20.0, 1000.0, SMART_GATE_RELEASE_MS),
                                           ('gate_hold', 'gate_hold', 0.0, 300.0, SMART_GATE_HOLD_MS),
                                           ('gate_hush', 'gate_hush', 0.0, 1.0, SMART_GATE_HUSH)):
            try:
                val = max(lo, min(hi, float(data.get(key, default))))
            except (TypeError, ValueError):
                val = default
            setattr(amp, attr, val)
            self._gate_widget_set(attr, val)
        self._gate_refresh_ui()

        self._apply_gain_state(data)

        if 'hum_on' in data:
            amp.hum.on = bool(data['hum_on'])
            self.hum_var.set(amp.hum.on)
        if 'hum_base_hz' in data:
            amp.hum.set_base(float(data['hum_base_hz']))
            self.hum_hz_var.set(str(int(data['hum_base_hz'])))

        pedal_data = data.get('pedals', {})
        if 'order' in pedal_data:
            order = normalize_order(pedal_data['order'])
            if order is not None:
                amp.pedals.order = order
        for field in PEDAL_PROFILE_FIELDS:
            if field == 'order':
                continue
            if field in pedal_data:
                setattr(amp.pedals, field, pedal_data[field])
            else:
                # A profile is a whole sound, not a patch: a setting it doesn't mention (saved before that
                # pedal or option existed, e.g. the phaser) goes back to its factory value, rather than
                # keeping whatever the previous profile had set.
                setattr(amp.pedals, field, PEDAL_FACTORY_VALUES[field])
        self._rebuild_pedals_ui()  # also re-applies amp.pedals.order via _relayout_pedals()

        if 'midi_mappings' in data:
            # Replace only the pedal-related slice of the live MIDI map —
            # everything else (transport, EQ/amp) is controller wiring
            # that isn't part of "this particular sound" and is left as
            # the player currently has it. A profile saved before this
            # feature existed has no 'midi_mappings' key at all, so it
            # falls through here and leaves the whole map untouched
            # rather than silently blanking out pedal mappings it never
            # captured.
            self.midi_mappings = {k: v for k, v in self.midi_mappings.items()
                                   if MIDI_TARGETS_BY_ID.get(v, {}).get('category') != 'Pedals'}
            for key_str, tid in data['midi_mappings'].items():
                target = MIDI_TARGETS_BY_ID.get(tid)
                if target is None or target['category'] != 'Pedals':
                    continue
                kind, _, num_str = key_str.partition(':')
                try:
                    self.midi_mappings[(kind, int(num_str))] = tid
                except ValueError:
                    pass
            self._refresh_midi_ui()
            self._save_midi_mappings()
            self._lpd8_refresh_leds(force=True)   # pad->pedal mappings just changed

        if 'tuning' in data:
            self._restore_tuning(data['tuning'])
        self._scenes_from_profile(data)

        notes = data.get('notes')
        self.profile_notes.delete('1.0', 'end')
        if isinstance(notes, str):
            self.profile_notes.insert('1.0', notes)

        name = data.get('name') or pathlib.Path(path).stem
        self._current_profile_path = path
        self._set_profile_label(name)
        self._mark_profile_clean()
        if path:
            self._recent_add(path)

        if missing:
            missing_str = '\n'.join(f'  • {m}' for m in missing)
            messagebox.showerror(
                'Files missing from profile',
                f'"{name}" refers to files that could not be found:\n\n'
                f'{missing_str}\n\n'
                f'Everything else in the profile was loaded; load the missing '
                f'file(s) manually from the Amp page on the Rig tab if you have them '
                f'elsewhere.'
            )

    def _save_profile(self):
        default_name = pathlib.Path(self._current_profile_path).stem if self._current_profile_path else 'My Tone'
        path = filedialog.asksaveasfilename(
            title='Save Tone Profile',
            initialdir=(self._last_profile_dir or str(PROFILE_DIR)),
            initialfile=default_name + PROFILE_EXT,
            defaultextension=PROFILE_EXT,
            filetypes=[('SoloTone Profile', f'*{PROFILE_EXT}'), ('All files', '*.*')])
        if not path: return False
        return self._save_profile_to(path)

    def _save_profile_to(self, path):
        """Write the current rig to path as a profile. Returns True when it was saved."""
        self._last_profile_dir = str(pathlib.Path(path).parent)
        name = pathlib.Path(path).stem
        data = self._gather_profile_dict(name)
        try:
            with open(path, 'w') as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            messagebox.showerror('Save failed', str(e))
            return False
        self._current_profile_path = path
        self._set_profile_label(name)
        self._mark_profile_clean()
        self._recent_add(path)
        self.say(f'Saved "{name}".', 'ok')
        return True

    def _profile_signature(self):
        try:
            return json.dumps(self._gather_profile_dict(''), sort_keys=True, default=str)
        except Exception:
            return None

    def _mark_profile_clean(self):
        """Remember the rig as it is now, so quitting can tell whether anything changed since the last load or save."""
        self._profile_baseline = self._profile_signature()

    def _profile_dirty(self):
        base = getattr(self, '_profile_baseline', None)
        return base is not None and self._profile_signature() not in (None, base)

    def _new_profile(self):
        """A blank rig that belongs to no file yet: no capture or IRs, pedals at factory settings (all off), EQ flat.
        The guitar tuning and controller mappings stay as they are. Unsaved changes are asked about first."""
        if not self._confirm_unsaved('starting a new profile', 'discard them'):
            return
        _trail('new profile')
        prev = None
        if getattr(self, '_profile_baseline', None) is not None:
            try:
                prev = (self._gather_profile_dict(self.profile_lbl.cget('text')), self._current_profile_path,
                        self._profile_baseline)
            except Exception:
                prev = None
        blank = {
            'name': 'New profile', 'notes': '', 'nam_path': None, 'ir_paths': [None] * MAX_IR_SLOTS, 'ir_active': -1,
            'ir_labels': [''] * MAX_IR_SLOTS, 'eq_on': True, 'eq_band_gains': [0.0] * len(self.eq_sliders), 'eq_level': 0.0,
            'gate_threshold': 0.01, 'in_gain': 1.0, 'out_gain': 1.0, 'hum_on': False,
            'pedals': {'order': list(DEFAULT_PEDAL_ORDER)},
        }
        self._apply_profile(blank, None)
        self.say('New blank profile. Use Save to give it a name.', 'ok', 10,
                 action=('Undo', lambda: self._undo_profile_load(prev)) if prev else None)

    def _confirm_unsaved(self, doing='quitting', no_means='quit without saving'):
        """Ask what to do with unsaved changes. Returns True when `doing` may go ahead."""
        if not self._profile_dirty():
            return True
        what = ('"%s"' % pathlib.Path(self._current_profile_path).stem) if self._current_profile_path else 'this rig'
        ans = messagebox.askyesnocancel(
            'Unsaved changes',
            f'You have unsaved changes to {what}.\n\nSave them before {doing}?\n\n'
            f'Yes: save.   No: {no_means}.   Cancel: go back.')
        if ans is None:
            return False
        if ans:
            if self._current_profile_path:
                return self._save_profile_to(self._current_profile_path)
            return bool(self._save_profile())
        return True

    def _load_profile(self):
        path = filedialog.askopenfilename(
            title='Load Tone Profile',
            initialdir=(self._last_profile_dir or str(PROFILE_DIR)),
            filetypes=[('SoloTone Profile', f'*{PROFILE_EXT}'), ('All files', '*.*')])
        if not path: return
        self._load_profile_path(path)

    def _load_profile_path(self, path):
        _trail(f'load profile {path}')
        self._last_profile_dir = str(pathlib.Path(path).parent)
        try:
            with open(path) as f:
                data = json.load(f)
        except Exception as e:
            messagebox.showerror('Load failed', f'Could not read profile:\n{e}')
            return
        if not isinstance(data, dict) or 'solotone_profile' not in data:
            messagebox.showerror('Load failed', 'Not a valid SoloTone profile file.')
            return
        # remember the rig that was up, so a mis-click can be undone
        prev = None
        if getattr(self, '_profile_baseline', None) is not None:
            try:
                prev = (self._gather_profile_dict(self.profile_lbl.cget('text')), self._current_profile_path,
                        self._profile_baseline)
            except Exception:
                prev = None
        self._apply_profile(data, path)
        name = data.get('name') or pathlib.Path(path).stem
        self.say(f'Loaded "{name}".', 'ok', 10, action=('Undo', lambda: self._undo_profile_load(prev)) if prev else None)

    def _undo_profile_load(self, prev):
        d, path, base = prev
        self._apply_profile(d, path)
        self._profile_baseline = base
        self.say('Went back to the previous rig.', 'ok')

    # ── per-pedal mini-presets ───────────────────────────────
    # Same JSON-file idea as Tone Profiles, scoped to one pedal's own
    # fields (PEDAL_PRESET_FIELDS) instead of the whole chain, so a
    # favorite pedal setting can be reused across different profiles
    # rather than being locked inside whichever profile it was saved in.

    def _save_pedal_preset(self, code):
        default_dir = PEDAL_PRESET_DIR / code
        default_dir.mkdir(exist_ok=True)
        title = PEDAL_SECTION_TITLES[code]
        path = filedialog.asksaveasfilename(
            title=f'Save {title} Preset',
            initialdir=str(default_dir),
            defaultextension=PEDAL_PRESET_EXT,
            filetypes=[('SoloTone Pedal Preset', f'*{PEDAL_PRESET_EXT}'), ('All files', '*.*')])
        if not path: return
        name = pathlib.Path(path).stem
        data = {
            'solotone_pedal_preset': PEDAL_PRESET_FORMAT_VERSION,
            'pedal': code,
            'name': name,
            'fields': {f: getattr(self.amp.pedals, f) for f in PEDAL_PRESET_FIELDS[code]},
        }
        try:
            with open(path, 'w') as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            messagebox.showerror('Save failed', str(e))
            return
        self._pedal_preset_name[code] = name
        lbl = getattr(self, '_pedal_preset_labels', {}).get(code)
        if lbl is not None:
            lbl.configure(text=f'Preset: {name}', fg=FG)

    def _load_pedal_preset(self, code):
        default_dir = PEDAL_PRESET_DIR / code
        title = PEDAL_SECTION_TITLES[code]
        path = filedialog.askopenfilename(
            title=f'Load {title} Preset',
            initialdir=(str(default_dir) if default_dir.is_dir() else str(PEDAL_PRESET_DIR)),
            filetypes=[('SoloTone Pedal Preset', f'*{PEDAL_PRESET_EXT}'), ('All files', '*.*')])
        if not path: return
        try:
            with open(path) as f:
                data = json.load(f)
        except Exception as e:
            messagebox.showerror('Load failed', f'Could not read preset:\n{e}')
            return
        if not isinstance(data, dict) or 'solotone_pedal_preset' not in data:
            messagebox.showerror('Load failed', 'Not a valid SoloTone pedal preset file.')
            return
        preset_pedal = data.get('pedal')
        if preset_pedal != code:
            other_title = PEDAL_SECTION_TITLES.get(preset_pedal, preset_pedal)
            messagebox.showerror('Load failed',
                f'This preset is for {other_title}, not {title}.')
            return
        fields = data.get('fields', {})
        for f in PEDAL_PRESET_FIELDS[code]:
            if f in fields:
                setattr(self.amp.pedals, f, fields[f])
            else:
                # a preset saved before this option existed (e.g. a Reverb preset made before the reverb
                # had types) means the original behaviour: the factory value, not whatever is set now
                setattr(self.amp.pedals, f, PEDAL_FACTORY_VALUES[f])
        self._pedal_preset_name[code] = data.get('name') or pathlib.Path(path).stem
        self._rebuild_pedals_ui()  # simplest way to reflect every changed slider/radio/checkbox at once

    def _load_nam_from_path(self, path, silent=False):
        """Load a NAM file from an explicit path. Returns True on success.
        If silent=True, skips the error dialog (used during session restore)."""
        try:
            nam, name = load_nam(path)
        except Exception as e:
            if not silent:
                messagebox.showerror('NAM load error', str(e))
            return False
        with self.amp.lock:
            self.amp.nam    = nam
            self.amp.nam_on = True
        self.nam_on_var.set(True)
        self.nam_lbl.configure(text=name, fg=FG)
        self.nam_info.configure(
            text=f'Receptive field: {nam.rf} samples  ({nam.rf/SAMPLE_RATE*1000:.1f} ms)')
        self._current_nam_path = path
        return True

    def _load_nam(self):
        path = filedialog.askopenfilename(title='Load NAM file',
            initialdir=(self._last_nam_dir or str(NAM_DIR)),
            filetypes=[('NAM files','*.nam'),('All files','*.*')])
        if not path: return
        self._last_nam_dir = str(pathlib.Path(path).parent)
        self._load_nam_from_path(path)

    def _clear_nam(self):
        with self.amp.lock: self.amp.nam = None
        self.nam_lbl.configure(text='No file loaded', fg=DIM)
        self.nam_info.configure(text='')
        self._current_nam_path = None

    def _load_ir_from_path(self, idx, path, silent=False):
        """Load an IR WAV from an explicit path into slot idx. Returns True on success.
        If silent=True, skips the error dialog (used during session restore)."""
        try:
            arr, name = load_ir(path)
        except Exception as e:
            if not silent:
                messagebox.showerror('IR load error', str(e))
            return False
        with self.amp.lock:
            self.amp.ir_slots[idx].load(arr)
            self.amp.ir_loaded[idx] = True
        self.ir_slot_rows[idx]['lbl'].configure(text=name, fg=FG)
        self._current_ir_paths[idx] = path
        if self.amp.ir_active == -1:
            self._select_ir(idx)
        return True

    def _load_ir(self, idx):
        path = filedialog.askopenfilename(title=f'Load IR',
            initialdir=(self._last_ir_dir or str(IR_DIR)),
            filetypes=[('WAV files','*.wav'),('All files','*.*')])
        if not path: return
        self._last_ir_dir = str(pathlib.Path(path).parent)
        self._load_ir_from_path(idx, path)

    def _clear_ir(self, idx):
        with self.amp.lock:
            self.amp.ir_slots[idx] = IRConv()
            self.amp.ir_loaded[idx] = False
            if self.amp.ir_active == idx: self.amp.ir_active = -1
        self.ir_slot_rows[idx]['lbl'].configure(text='(empty)', fg=DIM)
        self._current_ir_paths[idx] = None
        self.ir_active_var.set(-1)
        self._refresh_ab_label()
        # The audio thread already no-ops blending against an unloaded
        # slot (falls back to bypass), but leaving the checkbox showing
        # "on" while it's silently doing nothing would be confusing.
        if idx in (self.ir_ab_a.get(), self.ir_ab_b.get()) and self.ir_blend_on_var.get():
            self.ir_blend_on_var.set(False)
            self.amp.ir_blend_on = False

    def _select_ir(self, idx):
        self.amp.ir_active = idx
        self.ir_active_var.set(idx)

    def _set_ab(self, which, idx):
        if which == 'a':
            self.ir_ab_a.set(idx)
            self.amp.ir_blend_a = idx
            self.ir_slot_rows[idx]['ab_a'].configure(bg=ACCENT, fg=ACCENT_DARK)
        else:
            self.ir_ab_b.set(idx)
            self.amp.ir_blend_b = idx
            self.ir_slot_rows[idx]['ab_b'].configure(bg='#2a5c8a', fg=FG)
        self._refresh_ab_label()

    def _toggle_ab(self):
        a, b = self.ir_ab_a.get(), self.ir_ab_b.get()
        if a < 0 and b < 0: return
        cur = self.ir_active_var.get()
        target = b if cur == a else a
        if target >= 0:
            self._select_ir(target)

    def _refresh_ab_label(self):
        a, b = self.ir_ab_a.get(), self.ir_ab_b.get()
        an = self.ir_label_vars[a].get() if a >= 0 else '—'
        bn = self.ir_label_vars[b].get() if b >= 0 else '—'
        self.ab_lbl.configure(text=f'A: {an}   B: {bn}')

    def _toggle_ir_blend(self):
        on = self.ir_blend_on_var.get()
        a, b = self.ir_ab_a.get(), self.ir_ab_b.get()
        if on and (a < 0 or b < 0 or not self.amp.ir_loaded[a] or not self.amp.ir_loaded[b]):
            self.say('Blend needs an A and a B slot: use the A/B buttons on two loaded IR rows first.', 'warn', 10)
            self.ir_blend_on_var.set(False)
            return
        self.amp.ir_blend_a = a
        self.amp.ir_blend_b = b
        self.amp.ir_blend_on = on

    def _set_ir_blend(self, v):
        frac = float(v) / 100.0
        self.amp.ir_blend = frac
        self.ir_blend_lbl.set(f'{100-int(round(v))}% A / {int(round(v))}% B')

    def _eq_band_changed(self, i, db):
        with self.amp.lock: self.amp.eq.set_gain(i, db)

    def _set_eq_level(self, db):
        with self.amp.lock: self.amp.eq.set_level(db)

    def _eq_reset(self):
        self._updating = True
        for sl in self.eq_sliders: sl.set(0)
        self.eq_level_sl.set(0)
        self._updating = False
        for i in range(len(self.eq_sliders)):
            with self.amp.lock: self.amp.eq.set_gain(i, 0.0)
        with self.amp.lock: self.amp.eq.set_level(0.0)
        for vv in self.eq_val_vars: vv.set('+0 dB')
        self.eq_level_val.set('+0 dB')

    # ── TAB 3: Looper ────────────────────────────────────────

    # ── TAB: Record (takes + re-amp) ─────────────────────────

    METER_FLOOR_DB = -60.0

    def _tab_record(self, root):
        inner = self._scrollable(root)

        rec_sec = self._sec(inner, 'Recording')
        r1 = tk.Frame(rec_sec, bg=PANEL); r1.pack(fill='x', padx=10, pady=(8,4))
        tk.Label(r1, text='Save to:', bg=PANEL, fg=FG, font=(FF,11)).pack(side='left')
        self.rec_dir_lbl = tk.Label(r1, text='', bg=PANEL, fg=DIM, font=(FF,10), anchor='w')
        self.rec_dir_lbl.pack(side='left', padx=8, fill='x', expand=True)
        ttk.Button(r1, text='Open folder', command=self._rec_open_folder).pack(side='right')
        ttk.Button(r1, text='Change…', command=self._rec_choose_folder).pack(side='right', padx=6)

        r2 = tk.Frame(rec_sec, bg=PANEL); r2.pack(fill='x', padx=10, pady=2)
        ttk.Checkbutton(r2, text='Also record the dry guitar  (the raw input, for re-amping later)',
                        variable=self.rec_dry_var).pack(anchor='w')
        ttk.Checkbutton(r2, text='Include looper playback in the take',
                        variable=self.rec_loop_var).pack(anchor='w', pady=(2,0))
        tk.Label(rec_sec,
                 text='Each take is two mono 32-bit float WAV files, sample-aligned, that open straight in '
                      'Audacity, Audition or any DAW. The metronome click and Master Volume are never recorded.',
                 bg=PANEL, fg=DIM, font=(FF,9), anchor='w', justify='left', wraplength=700
                 ).pack(fill='x', padx=10, pady=(6,4))

        tk.Label(rec_sec, text='Takes this session', bg=PANEL, fg=FG, font=(FF,10, 'bold'),
                 anchor='w').pack(fill='x', padx=10, pady=(6,2))
        lb_row = tk.Frame(rec_sec, bg=PANEL); lb_row.pack(fill='x', padx=10, pady=(0,4))
        self.rec_list = tk.Listbox(lb_row, height=5, bg=BG_WELL, fg=FG, font=(FF,10),
                                    selectbackground=ACCENT_DIM, selectforeground=FG,
                                    relief='flat', highlightthickness=1,
                                    highlightbackground='#2c333b', highlightcolor=ACCENT,
                                    activestyle='none', exportselection=False)
        lb_sb = ttk.Scrollbar(lb_row, orient='vertical', command=self.rec_list.yview)
        self.rec_list.configure(yscrollcommand=lb_sb.set)
        self.rec_list.pack(side='left', fill='x', expand=True)
        lb_sb.pack(side='left', fill='y')
        tb = tk.Frame(rec_sec, bg=PANEL); tb.pack(fill='x', padx=10, pady=(0,10))
        ttk.Button(tb, text='Open wet', command=lambda: self._rec_open_take('wet')).pack(side='left')
        ttk.Button(tb, text='Open dry', command=lambda: self._rec_open_take('dry')).pack(side='left', padx=6)
        ttk.Button(tb, text='Show in folder', command=self._rec_reveal_take).pack(side='left')
        ttk.Button(tb, text='Re-amp this take’s dry  ↓', command=self._reamp_use_take).pack(side='right')

        ra_sec = self._sec(inner, 'Re-amp a recording')
        self.reamp_sound_lbl = tk.Label(ra_sec, text='', bg=PANEL, fg=ACCENT, font=(FF,10), anchor='w')
        self.reamp_sound_lbl.pack(fill='x', padx=10, pady=(8,0))
        tk.Label(ra_sec,
                 text='Runs any WAV (a dry DI, a vocal-free stem, a take from another session) through the '
                      'amp, cab, EQ and pedals exactly as they are set right now, and saves the result next to the file.',
                 bg=PANEL, fg=DIM, font=(FF,9), anchor='w', justify='left', wraplength=700
                 ).pack(fill='x', padx=10, pady=(2,6))
        sr_row = tk.Frame(ra_sec, bg=PANEL); sr_row.pack(fill='x', padx=10, pady=2)
        tk.Label(sr_row, text='WAV file:', bg=PANEL, fg=FG, font=(FF,11)).pack(side='left')
        ttk.Button(sr_row, text='Browse…', command=self._reamp_browse).pack(side='right')
        tk.Entry(sr_row, textvariable=self.reamp_src_var, bg=BG_WELL, fg=FG, insertbackground=FG,
                 relief='flat', font=(FF,10), highlightthickness=1,
                 highlightbackground='#2c333b', highlightcolor=ACCENT
                 ).pack(side='left', fill='x', expand=True, padx=8, ipady=4)
        ttk.Checkbutton(ra_sec, text=f'Normalize the input peak to {REAMP_NORMALIZE_PEAK_DB:.0f} dBFS first  '
                                      '(for DI files recorded at different levels)',
                        variable=self.reamp_norm_var).pack(anchor='w', padx=10, pady=(4,6))
        go_row = tk.Frame(ra_sec, bg=PANEL); go_row.pack(fill='x', padx=10, pady=(2,4))
        self.reamp_go_btn = ttk.Button(go_row, text='▶  RE-AMP', style='Go.TButton',
                                        command=self._reamp_run)
        self.reamp_go_btn.pack(side='left')
        self.reamp_cancel_btn = ttk.Button(go_row, text='Cancel', command=self._reamp_cancel,
                                            state='disabled')
        self.reamp_cancel_btn.pack(side='left', padx=8)
        self.reamp_prog = tk.Canvas(go_row, height=18, bg=BG_WELL, highlightthickness=1,
                                     highlightbackground='#2c333b')
        self.reamp_prog.pack(side='left', fill='x', expand=True, padx=8)
        self.reamp_status_lbl = tk.Label(ra_sec, text='', bg=PANEL, fg=DIM, font=(FF,10), anchor='w',
                                          justify='left', wraplength=700)
        self.reamp_status_lbl.pack(fill='x', padx=10, pady=(2,4))
        res_row = tk.Frame(ra_sec, bg=PANEL); res_row.pack(fill='x', padx=10, pady=(0,10))
        self.reamp_open_btn = ttk.Button(res_row, text='Open result', command=self._reamp_open_result,
                                          state='disabled')
        self.reamp_open_btn.pack(side='left')
        self.reamp_reveal_btn = ttk.Button(res_row, text='Show in folder', command=self._reamp_reveal_result,
                                            state='disabled')
        self.reamp_reveal_btn.pack(side='left', padx=6)

        self._rec_refresh_dir_label()
        self._rec_refresh_takes()
        self._reamp_refresh_result_buttons()

    # ── recording: folder, start/stop, polling ───────────────

    def _rec_default_dir(self):
        return pathlib.Path.home() / 'Documents' / 'SoloTone Recordings'

    def _rec_refresh_dir_label(self):
        if hasattr(self, 'rec_dir_lbl'):
            self.rec_dir_lbl.configure(
                text=str(self._rec_dir) if self._rec_dir else 'not chosen yet — you will be asked on the first take')

    def _rec_choose_folder(self):
        """Ask where recordings go. Starts in Documents/SoloTone Recordings
        (created if missing) so accepting the default is one click."""
        start = pathlib.Path(self._rec_dir) if self._rec_dir else self._rec_default_dir()
        try:
            start.mkdir(parents=True, exist_ok=True)
        except OSError:
            start = pathlib.Path.home()
        chosen = filedialog.askdirectory(title='Choose where SoloTone saves recordings',
                                         initialdir=str(start), mustexist=False)
        if not chosen:
            return None
        self._rec_dir = str(pathlib.Path(chosen))
        self._rec_refresh_dir_label()
        self._save_session()
        return pathlib.Path(self._rec_dir)

    def _rec_open_folder(self):
        folder = pathlib.Path(self._rec_dir) if self._rec_dir else self._rec_default_dir()
        if not folder.exists():
            try: folder.mkdir(parents=True, exist_ok=True)
            except OSError: return
        open_with_default_app(folder)

    def _rec_profile_name(self):
        p = self._current_profile_path
        return pathlib.Path(p).stem if p else 'SoloTone'

    def _rec_toggle(self):
        self._rec_set(self._rec is None)

    def _rec_set(self, on):
        """The one entry point for button, footswitch/pad and keybind: start
        or stop a take, keeping rec_var (the pad LED's source) in step."""
        if on:
            if not self._rec_start():
                self.rec_var.set(False)
        else:
            self._rec_stop()

    def _rec_start(self):
        if self._rec is not None:
            return True
        if not self.amp.running:
            self.say('Start the amp first (top left), then record.', 'warn')
            return False
        if not self._rec_dir:
            if self._rec_choose_folder() is None:
                return False                  # cancelled the folder choice: no take
        folder = pathlib.Path(self._rec_dir)
        stamp = time.strftime('%Y-%m-%d %H-%M-%S')
        base = f'{safe_filename(self._rec_profile_name())} - {stamp}'
        try:
            folder.mkdir(parents=True, exist_ok=True)
            wet = unique_path(folder / f'{base} (wet).wav')
            dry = unique_path(folder / f'{base} (dry).wav') if self.rec_dry_var.get() else None
            rec = Recorder(wet, dry, include_looper=self.rec_loop_var.get())
        except OSError as e:
            messagebox.showerror('Cannot record', f'Could not create the recording files in\n{folder}\n\n{e}')
            return False
        self._rec = rec
        self.amp.recorder = rec
        self.rec_var.set(True)
        self._rec_update_status()
        return True

    def _rec_stop(self):
        rec = self._rec
        if rec is None:
            self.rec_var.set(False)
            return
        self.amp.recorder = None
        self._rec = None
        secs = rec.stop()
        self._rec_takes.append(dict(wet=rec.wet_path, dry=rec.dry_path, seconds=secs,
                                     when=time.strftime('%H:%M:%S'), dropped=rec.dropped,
                                     error=rec.error))
        self.rec_var.set(False)
        self._rec_refresh_takes()
        if rec.error:
            messagebox.showerror('Recording problem',
                                 f'The take stopped early because of a disk error:\n\n{rec.error}')
        elif rec.dropped:
            messagebox.showwarning('Recording problem',
                                   f'{rec.dropped} audio blocks were dropped because the disk could not '
                                   'keep up. The take has gaps.')
        self._rec_update_status()
        if not rec.error and not rec.dropped:
            self.say(f'Take saved: {secs:.1f} s.', 'ok', 10)

    def _rec_last_take(self):
        return self._rec_takes[-1] if self._rec_takes else None

    def _rec_update_status(self):
        """Footer status text, the Open/Folder buttons, and the REC button
        look. Cheap; called when state changes and from the poll loop."""
        try:
            if self._rec is not None:
                self.rec_btn.configure(text='■  STOP', bg=RED, fg='white')
                self.rec_status_lbl.configure(
                    text='Recording wet' + (' + dry' if self._rec.dry_path else ''), fg=FG)
            else:
                self.rec_btn.configure(text='●  REC', bg='#2c333b', fg=RED)
                last = self._rec_last_take()
                if not self.amp.running:
                    msg, col = 'Start the amp to record', DIM
                elif last:
                    msg, col = (f'Saved {last["seconds"]:.1f}s at {last["when"]}', FG)
                else:
                    msg, col = 'Ready — wet' + (' + dry' if self.rec_dry_var.get() else '') + ' mono WAVs', DIM
                self.rec_status_lbl.configure(text=msg, fg=col)
                self.rec_time_lbl.configure(fg=DIM)
            state = 'normal' if self._rec_last_take() else 'disabled'
            self.rec_open_btn.configure(state=state)
            self.rec_folder_btn.configure(state=state)
        except tk.TclError:
            pass

    def _rec_open_last(self):
        t = self._rec_last_take()
        if t: open_with_default_app(t['wet'])

    def _rec_reveal_last(self):
        t = self._rec_last_take()
        if t: reveal_in_file_manager(t['wet'])

    def _rec_take_text(self, t):
        m, s = divmod(int(round(t['seconds'])), 60)
        kind = 'wet + dry' if t['dry'] else 'wet'
        flag = '   ⚠ incomplete' if (t.get('error') or t.get('dropped')) else ''
        name = re.sub(r' \((?:wet|dry)\)(?: \(\d+\))?\.wav$', '', pathlib.Path(t['wet']).name)
        return f"{t['when']}   {name}   {m}:{s:02d}   {kind}{flag}"

    def _rec_refresh_takes(self):
        if not hasattr(self, 'rec_list'):
            return
        try:
            self.rec_list.delete(0, 'end')
            for t in reversed(self._rec_takes):
                self.rec_list.insert('end', self._rec_take_text(t))
            if self._rec_takes:
                self.rec_list.selection_set(0)
        except tk.TclError:
            pass

    def _rec_selected_take(self):
        sel = self.rec_list.curselection() if hasattr(self, 'rec_list') else ()
        if not sel:
            return self._rec_last_take()
        return list(reversed(self._rec_takes))[sel[0]]

    def _rec_open_take(self, which):
        t = self._rec_selected_take()
        if not t:
            self.say('No takes yet: record something first.', 'warn'); return
        path = t.get(which)
        if not path:
            self.say('That take was recorded without the dry track.', 'warn'); return
        if not open_with_default_app(path):
            messagebox.showerror('Cannot open', f'Could not open\n{path}')

    def _rec_reveal_take(self):
        t = self._rec_selected_take()
        if t: reveal_in_file_manager(t['wet'])

    def _rec_draw_meter(self, db, clip):
        c = self.rec_meter
        c.delete('all')
        w = int(c.winfo_width() or 190)
        h = int(c.winfo_height() or 12)
        lo = self.METER_FLOOR_DB
        def xpos(d): return max(0, min(w, int((d - lo) / -lo * w)))
        x = xpos(db)
        col = RED if (clip or db > -3) else ('#f5a623' if db > -12 else ACCENT)
        if x > 0:
            c.create_rectangle(0, 0, x, h, fill=col, outline='')
        for tick in (-24, -12, -6, -3):
            tx = xpos(tick)
            c.create_line(tx, 0, tx, h, fill='#2c333b')
        if clip:
            c.create_text(w - 4, h // 2, text='CLIP', anchor='e', fill='white', font=(FF, 7, 'bold'))

    def _rec_tick(self):
        """Every 50 ms: meter, timer, button pulse, and the safety checks
        (amp stopped mid-take, disk error). Widgets are looked up by
        attribute each time so this keeps working across a theme rebuild."""
        try:
            peak = self.amp.peak_hold
            self.amp.peak_hold = 0.0
            db = 20.0 * math.log10(peak) if peak > 1e-6 else -90.0
            now = time.monotonic()
            self._rec_meter_db = max(db, self._rec_meter_db - 1.5)
            if peak > 1.0:
                self._rec_clip_until = now + 1.5
                self._clip_note()
            self._rec_draw_meter(self._rec_meter_db, now < getattr(self, '_rec_clip_until', 0.0))
            rec = self._rec
            if rec is not None:
                if not self.amp.running or rec.error:
                    self._rec_stop()
                else:
                    secs = rec.seconds
                    m, s = divmod(secs, 60)
                    self.rec_time_lbl.configure(text=f'{int(m):02d}:{s:04.1f}', fg=RED)
                    pulse = int(now * 2) % 2 == 0
                    self.rec_btn.configure(bg=RED if pulse else '#c24a4a')
            elif self._rec_amp_was_running != self.amp.running:
                self._rec_amp_was_running = self.amp.running
                self._rec_update_status()
            self._tick_n = getattr(self, '_tick_n', 0) + 1
            if self._tick_n % 20 == 0 and hasattr(self, 'reamp_sound_lbl'):
                self.reamp_sound_lbl.configure(text=f'Sound: {self._rec_profile_name()}'
                                               if self._current_profile_path else 'Sound: current settings')
            if self._tick_n % 20 == 0 and hasattr(self, 'tg_sound_lbl') and not getattr(self, '_tg_busy', False):
                self._tg_refresh_sound()
        except tk.TclError:
            pass
        except Exception:
            # Anything unexpected must not kill the timer for good: the next
            # tick would never be scheduled and the meter and counter would
            # freeze for the rest of the session.
            if not getattr(self, '_rec_tick_err_shown', False):
                self._rec_tick_err_shown = True
                traceback.print_exc()
        self.after(50, self._rec_tick)

    # ── Tank-G tab (optional add-on) ─────────────────────────

    @staticmethod
    def _open_url(url):
        __import__('webbrowser').open(url)

    def _tab_tankg(self, root):
        """Send the current sound to a Tank-G pedal running the UltraRig
        firmware. Only built when the tankg-bridge add-on is present."""
        api = self._tankg
        inner = self._scrollable(root)
        self._tg_ports = {}
        self._tg_state = None
        self._tg_busy = False
        self._tg_after_read = None
        self._tg_reread = False
        if not hasattr(self, '_tg_q'):
            self._tg_q = queue.Queue()
        if not hasattr(self, 'tg_port_var'):
            self.tg_port_var = tk.StringVar()
            self.tg_slot_var = tk.StringVar()
        self._tg_saved_port = getattr(self, '_tg_saved_port', None)

        sec = self._sec(inner, 'Tank-G pedal')
        # Up front, ahead of everything else: without the third-party firmware nothing on this tab can work.
        notice = tk.Frame(sec, bg=ACCENT_DIM, highlightthickness=1, highlightbackground=ACCENT)
        notice.pack(fill='x', padx=10, pady=(8, 2))
        tk.Label(notice, text='⚠  Needs the UltraRig firmware on your Tank-G', bg=ACCENT_DIM, fg=ACCENT,
                 font=(FF, 11, 'bold'), anchor='w').pack(fill='x', padx=10, pady=(8, 2))
        tk.Label(notice,
                 text='SoloTone talks to the pedal over USB using UltraRig\'s own commands. A Tank-G that is still '
                      'running the stock M-VAVE firmware does not understand them, so nothing on this tab will work '
                      'with it: it cannot be read and nothing can be sent. UltraRig is a separate, third-party '
                      'project (not made by SoloTone or M-VAVE). Installing it replaces the pedal\'s stock '
                      'firmware, so read its instructions first and keep the backup of your original firmware '
                      'that its installer saves.',
                 bg=ACCENT_DIM, fg=FG, font=(FF, 9), anchor='w', justify='left', wraplength=680
                 ).pack(fill='x', padx=10, pady=(0, 4))
        link = tk.Label(notice, text='Get UltraRig (firmware and installer) ↗', bg=ACCENT_DIM, fg=ACCENT,
                        font=(FF, 10, 'underline'), cursor='hand2', anchor='w')
        link.pack(anchor='w', padx=10, pady=(0, 8))
        link.bind('<Button-1>', lambda e: self._open_url(ULTRARIG_URL))
        self.tg_ultrarig_link = link
        tk.Label(sec,
                 text='Sends the sound you have loaded right now (capture, cab IR and the whole pedal chain) '
                      'to a M-VAVE Tank-G running the UltraRig firmware, and can save it as a preset on the pedal. '
                      'Close the UltraRig control page first: only one program can use the USB connection.',
                 bg=PANEL, fg=DIM, font=(FF, 9), anchor='w', justify='left', wraplength=700
                 ).pack(fill='x', padx=10, pady=(8, 4))
        ok, why = api.available()
        if not ok:
            tk.Label(sec, text=f'The Tank-G add-on can\'t run yet: {why}', bg=PANEL, fg=RED,
                     font=(FF, 10), anchor='w', justify='left', wraplength=700
                     ).pack(fill='x', padx=10, pady=(4, 10))
            return

        pr = tk.Frame(sec, bg=PANEL); pr.pack(fill='x', padx=10, pady=4)
        tk.Label(pr, text='Port:', bg=PANEL, fg=FG, font=(FF, 11), width=9).pack(side='left')
        self.tg_port_box = ttk.Combobox(pr, textvariable=self.tg_port_var, state='readonly', width=48)
        self.tg_port_box.pack(side='left', padx=4)
        ttk.Button(pr, text='⟳', width=3, command=self._tg_refresh_ports).pack(side='left', padx=4)
        self.tg_read_btn = ttk.Button(pr, text='Read pedal', command=self._tg_read)
        self.tg_read_btn.pack(side='left', padx=4)
        self.tg_status_lbl = tk.Label(sec, text='Not connected yet. Press Read pedal.', bg=PANEL, fg=DIM,
                                      font=(FF, 10), anchor='w', justify='left', wraplength=700)
        self.tg_status_lbl.pack(fill='x', padx=10, pady=(2, 8))

        fsec = self._sec(inner, 'Footswitches')
        fr = tk.Frame(fsec, bg=PANEL); fr.pack(fill='x', padx=10, pady=(8, 2))
        self.tg_fs_var = tk.StringVar(value='')
        self._tg_fs_now = ''                                    # what the pedal last reported
        self._tg_fs_ask = None
        self.tg_fs_btns = []
        for key, text in (('factory', 'Factory  (tap picks a preset)'), ('scenes', 'Scenes  (tap picks scene A to D)')):
            b = ttk.Radiobutton(fr, text=text, value=key, variable=self.tg_fs_var,
                                command=lambda k=key: self._tg_fs_pick(k))
            b.pack(side='left', padx=(0, 18))
            self.tg_fs_btns.append(b)
        self.tg_fs_lbl = tk.Label(fsec, text='', bg=PANEL, fg=ACCENT, font=(FF, 9), anchor='w')
        self.tg_fs_lbl.pack(fill='x', padx=10)
        tk.Label(fsec,
                 text='Saved on the pedal, so it works without SoloTone. Scenes: tap 1 to 4 for scene A to D; hold 1 '
                      'for the previous preset, 2 for the tuner, 3 for tap tempo, 4 for the next preset. In Scenes the '
                      'pedal\'s knobs no longer edit the sound (only Master).',
                 bg=PANEL, fg=DIM, font=(FF, 9), anchor='w', justify='left', wraplength=700
                 ).pack(fill='x', padx=10, pady=(2, 8))

        dest = self._sec(inner, 'Send the current sound')
        self.tg_sound_lbl = tk.Label(dest, text='', bg=PANEL, fg=ACCENT, font=(FF, 10), anchor='w')
        self.tg_sound_lbl.pack(fill='x', padx=10, pady=(8, 2))
        sr_ = tk.Frame(dest, bg=PANEL); sr_.pack(fill='x', padx=10, pady=4)
        tk.Label(sr_, text='Preset slot:', bg=PANEL, fg=FG, font=(FF, 11), width=9).pack(side='left')
        self.tg_slot_box = ttk.Combobox(sr_, textvariable=self.tg_slot_var, state='readonly', width=48)
        self.tg_slot_box.pack(side='left', padx=4)
        self._tg_user_picked = False
        self.tg_slot_box.bind('<<ComboboxSelected>>', lambda e: setattr(self, '_tg_user_picked', True))
        br = tk.Frame(dest, bg=PANEL); br.pack(fill='x', padx=10, pady=(6, 4))
        self.tg_save_btn = ttk.Button(br, text='⬆  SAVE TO SLOT', style='Go.TButton', command=self._tg_save)
        self.tg_save_btn.pack(side='left')
        self.tg_play_btn = ttk.Button(br, text='Play on pedal (don\'t save)', command=self._tg_play)
        self.tg_play_btn.pack(side='left', padx=8)
        self.tg_prog = ttk.Progressbar(br, mode='determinate', maximum=100)
        self.tg_prog.pack(side='left', fill='x', expand=True, padx=8)
        tk.Label(dest,
                 text='Save writes the NAM capture and the cab IR to free library slots on the pedal and stores the '
                      'preset. It never deletes anything, and asks before replacing a preset. Play on pedal only '
                      'loads the sound into the running pedal. The pedal\'s own input/output gain is not changed.',
                 bg=PANEL, fg=DIM, font=(FF, 9), anchor='w', justify='left', wraplength=700
                 ).pack(fill='x', padx=10, pady=(2, 6))

        lg = tk.Frame(dest, bg=PANEL); lg.pack(fill='x', padx=10, pady=(0, 10))
        self.tg_log = tk.Text(lg, height=9, bg=BG_WELL, fg=FG, font=(FF, 9), relief='flat', wrap='word',
                              highlightthickness=1, highlightbackground='#2c333b', state='disabled')
        lsb = ttk.Scrollbar(lg, orient='vertical', command=self.tg_log.yview)
        self.tg_log.configure(yscrollcommand=lsb.set)
        self.tg_log.pack(side='left', fill='x', expand=True)
        lsb.pack(side='left', fill='y')
        self._tg_btns = [self.tg_read_btn, self.tg_save_btn, self.tg_play_btn] + self.tg_fs_btns

        self._tg_refresh_ports()
        self._tg_fill_slots()
        self._tg_refresh_sound()
        if not getattr(self, '_tg_polling', False):
            self._tg_polling = True
            self.after(100, self._tg_poll)

    def _tg_refresh_sound(self):
        try:
            self.tg_sound_lbl.configure(text=f'Sound: {self._rec_profile_name()}'
                                        if self._current_profile_path else 'Sound: current settings (not saved as a profile)')
        except (tk.TclError, AttributeError):
            pass

    def _tg_port_device(self):
        return self._tg_ports.get(self.tg_port_var.get())

    def _tg_select_port(self, device):
        for label, dev in self._tg_ports.items():
            if dev == device:
                self.tg_port_var.set(label)
                return True
        return False

    # ── status bar: one line at the very bottom, and a short history of what the program said ──

    STATUS_COLORS = {'info': '#8aa0b0', 'ok': '#4ade80', 'warn': '#ffd166', 'bad': '#ff6b6b'}

    def _build_statusbar(self):
        self._status_hist = collections.deque(maxlen=50)
        self._status_until = 0.0
        self._status_action = None
        self._status_hist_win = None
        bar = tk.Frame(self, bg='#06080a')
        bar.pack(side='bottom', fill='x')
        self.status_dot = tk.Label(bar, text='●', bg='#06080a', fg=self.STATUS_COLORS['info'], font=(FF, 9))
        self.status_dot.pack(side='left', padx=(10, 4))
        self.status_lbl = tk.Label(bar, text='', bg='#06080a', fg=DIM, font=(FF, 9), anchor='w', cursor='hand2')
        self.status_lbl.pack(side='left', fill='x', expand=True, pady=2)
        self.status_act = tk.Label(bar, text='', bg='#06080a', fg=ACCENT, font=(FF, 9, 'underline'), cursor='hand2')
        self.status_act.pack(side='left', padx=(0, 6))
        self.status_act.bind('<Button-1>', lambda e: self._status_run_action())
        hist = tk.Label(bar, text='history ▴', bg='#06080a', fg=DIM, font=(FF, 8), cursor='hand2')
        hist.pack(side='right', padx=10)
        for w in (hist, self.status_lbl):
            w.bind('<Button-1>', lambda e: self._status_history())
        self.after(300, self._status_tick)

    def say(self, text, kind='info', ttl=8.0, action=None):
        """Show one line in the status bar. kind: info / ok / warn / bad. action=(label, fn) adds a link (e.g. Undo)."""
        text = ' '.join(str(text).split())
        try:
            self._status_hist.append((time.strftime('%H:%M:%S'), kind, text))
            self._status_until = time.monotonic() + (ttl if kind != 'bad' else max(ttl, 12.0))
            self._status_action = action
            self.status_lbl.configure(text=text, fg=FG if kind != 'info' else DIM)
            self.status_dot.configure(fg=self.STATUS_COLORS.get(kind, self.STATUS_COLORS['info']))
            self.status_act.configure(text=action[0] if action else '')
        except (tk.TclError, AttributeError):
            pass

    def _status_run_action(self):
        act, self._status_action = self._status_action, None
        try:
            self.status_act.configure(text='')
        except tk.TclError:
            pass
        if act:
            try:
                act[1]()
            except Exception as e:
                self.say(f'That did not work: {e}', 'bad')

    def _status_idle_text(self):
        bits = []
        if self.amp.running:
            lat = ''
            try:
                li, lo = self.amp.stream.latency
                lat = f'{(li + lo) * 1000:.0f} ms round trip'
            except Exception:
                pass
            bits.append('Amp running' + (f' · {lat}' if lat else ''))
            if self.amp.xruns:
                bits.append(f'{self.amp.xruns} dropouts')
        else:
            bits.append('Amp stopped. Press START AMP to play.')
        if getattr(self, '_tg_present', False):
            bits.append('Tank-G connected' + (' · LIVE' if self._live_state == 'live' else ''))
        return '  ·  '.join(bits)

    def _status_tick(self):
        try:
            if time.monotonic() >= self._status_until:
                self._status_action = None
                self.status_act.configure(text='')
                self.status_lbl.configure(text=self._status_idle_text(), fg=DIM)
                self.status_dot.configure(fg='#3a4650' if not self.amp.running else self.STATUS_COLORS['ok'])
            self._update_title()
            self._audio_watch()
        except (tk.TclError, AttributeError):
            pass
        self.after(1000, self._status_tick)

    def _status_history(self):
        w = self._status_hist_win
        if w is not None and w.winfo_exists():
            w.lift(); return
        w = self._status_hist_win = tk.Toplevel(self)
        w.title('Messages')
        w.configure(bg=BG)
        w.geometry('620x320')
        txt = tk.Text(w, bg=PANEL, fg=FG, font=(FF, 9), bd=0, wrap='word', padx=8, pady=6)
        txt.pack(fill='both', expand=True)
        for col in self.STATUS_COLORS:
            txt.tag_configure(col, foreground=self.STATUS_COLORS[col])
        for t, kind, msg in reversed(self._status_hist):
            txt.insert('end', f'{t}  ', 'info')
            txt.insert('end', msg + '\n', kind)
        if not self._status_hist:
            txt.insert('end', 'Nothing yet.')
        txt.configure(state='disabled')

    def _update_title(self):
        name = ''
        try:
            name = self.profile_lbl.cget('text')
        except tk.TclError:
            pass
        if name and name != 'No profile loaded':
            t = f'{"* " if self._profile_dirty() else ""}{name}  -  SoloTone  v{VERSION_FULL}'
        else:
            t = f'{"* " if self._profile_dirty() else ""}SoloTone  v{VERSION_FULL}'
        if t != self.title():
            self.title(t)

    def _audio_watch(self):
        """The audio device went away (unplugged, driver reset): say so instead of going silent."""
        a = self.amp
        stream = a.stream
        if a.running and stream is not None and getattr(stream, 'active', True) is False:
            try:
                if self._rec is not None:
                    self._rec_stop()
            except Exception:
                pass
            a.stop()
            self.amp_btn.configure(text='▶  START AMP')
            self.say('Audio stopped: the sound device was disconnected or reset. Reconnect it and press START AMP.', 'bad', 20)

    def _clip_note(self):
        now = time.monotonic()
        if now - getattr(self, '_clip_said', 0.0) > 15.0:
            self._clip_said = now
            self.say('Output is clipping. Lower Output Gain (or an Input Gain / drive) to keep it clean.', 'warn', 10)

    # ── hover tips ──
    def _tip(self, widget, text):
        """A small hover tip under a widget (also works on disabled ones)."""
        state = {'w': None}

        def show(_e=None):
            if state['w'] is not None:
                return
            t = tk.Toplevel(self)
            t.overrideredirect(True)
            try: t.attributes('-topmost', True)
            except tk.TclError: pass
            tx = text() if callable(text) else text
            tk.Label(t, text=tx, bg='#2a2f36', fg=FG, font=(FF, 9), padx=8, pady=3,
                     highlightthickness=1, highlightbackground='#4a5a66').pack()
            t.geometry('+%d+%d' % (widget.winfo_rootx(), widget.winfo_rooty() + widget.winfo_height() + 4))
            state['w'] = t

        def hide(_e=None):
            t, state['w'] = state['w'], None
            if t is not None:
                try: t.destroy()
                except tk.TclError: pass
        widget.bind('<Enter>', show, add='+')
        widget.bind('<Leave>', hide, add='+')
        widget.bind('<Button-1>', hide, add='+')

    # ── recent profiles, Ctrl+S / Ctrl+O ──
    def _recent_add(self, path):
        try:
            path = str(path)
            rec = [r for r in getattr(self, '_recent_profiles', []) if r != path]
            self._recent_profiles = ([path] + rec)[:10]
        except Exception:
            pass

    def _recent_menu(self, event=None):
        m = tk.Menu(self, tearoff=0)
        items = [r for r in getattr(self, '_recent_profiles', []) if pathlib.Path(r).is_file()]
        if not items:
            m.add_command(label='No recent profiles yet', state='disabled')
        for r in items:
            m.add_command(label=pathlib.Path(r).stem, command=lambda r=r: self._load_profile_path(r))
        try:
            x, y = (event.x_root, event.y_root) if event is not None else (self.winfo_pointerx(), self.winfo_pointery())
            m.tk_popup(x, y)
        finally:
            m.grab_release()

    def _quick_save(self):
        if self._current_profile_path:
            if self._save_profile_to(self._current_profile_path):
                self.say(f'Saved "{pathlib.Path(self._current_profile_path).stem}".', 'ok')
        else:
            self._save_profile()
        return 'break'

    def _quick_open(self):
        self._load_profile()
        return 'break'

    def _safe_text(self, widget, text):
        try:
            widget.configure(text=text)
        except tk.TclError:
            pass

    def _choice_menu(self, anchor, values, var, after=None):
        """Pop a menu of choices under a button and put the pick into var (used instead of drop-down boxes)."""
        m = tk.Menu(self, tearoff=0, bg='#1c1c1c', fg=FG, activebackground=ACCENT, activeforeground='#0a0a0a',
                    bd=0, font=(FF, 10))
        cur = var.get()
        for v in values:
            m.add_command(label=('✓  ' if v == cur else '     ') + v,
                          command=lambda v=v: (var.set(v), after() if after else None))
        try:
            m.tk_popup(anchor.winfo_rootx(), anchor.winfo_rooty() + anchor.winfo_height() + 2)
        finally:
            m.grab_release()

    def _tuner_panel_set(self, open_):
        """Fold the tuner and tuning rows away into the Tuner button (it stays on every page); the tuner keeps running.
        Opening it makes the window taller by the panel's height (and folding it gives that height back), so the amp and IR
        panel on the Rig tab is not squeezed out of view."""
        want = bool(open_)
        was = getattr(self, '_tuner_open', None)
        self._tuner_open = want
        try:
            if want:
                self._tuner_panel.pack(fill='x')
            else:
                self._tuner_panel.pack_forget()
            self.tuner_fold_btn.configure(text='Tuner ▴' if want else 'Tuner ▾')
            if was is not None and was != want and self.state() == 'normal':
                self.update_idletasks()
                grow = getattr(self, '_tuner_grew', 0)
                w, h = self.winfo_width(), self.winfo_height()
                if want:
                    ph = self._tuner_panel.winfo_reqheight()
                    room = max(0, self.winfo_screenheight() - 80 - h)         # never past the bottom of the screen
                    add = min(ph, room)
                    self._tuner_grew = add
                    if add:
                        self.geometry(f'{w}x{h + add}')
                elif grow:
                    self._tuner_grew = 0
                    self.geometry(f'{w}x{max(self.minsize()[1], h - grow)}')
        except tk.TclError:
            pass

    def _tg_title_poll(self):
        """Header word TANK-G turns green while the pedal is plugged in (checked every few seconds, without opening the port)."""
        try:
            if not (getattr(self, '_tg_busy', False) or self._live_state in ('live', 'starting')):
                self._tg_present = any(p[2] for p in self._tankg.find_ports())
            elif not hasattr(self, '_tg_present'):
                self._tg_present = True
            if getattr(self, '_tg_prev_present', None) is not None and self._tg_prev_present != self._tg_present:
                self.say('Tank-G connected.' if self._tg_present else 'Tank-G disconnected.',
                         'ok' if self._tg_present else 'warn')
            self._tg_prev_present = self._tg_present
            self.tg_title.configure(fg='#4ade80' if self._tg_present else DIM)
            # no pedal: Go live is greyed out (a hover tip says why); once live it stays usable so it can be stopped
            idle = self._live_state in ('off', 'error')
            self.live_btn.configure(state='disabled' if (idle and not self._tg_present) else 'normal')
        except Exception:
            pass
        self.after(3000, self._tg_title_poll)

    def _tg_refresh_ports(self):
        try:
            ports = self._tankg.find_ports()
        except Exception:
            ports = []
        self._tg_ports = {f'{dev}   {desc}' + ('   (Tank-G)' if pedal else ''): dev for dev, desc, pedal in ports}
        labels = list(self._tg_ports)
        self.tg_port_box.configure(values=labels)
        pedal = next((l for l in labels if l.endswith('(Tank-G)')), None)
        cur = self.tg_port_var.get()
        if pedal and not cur.endswith('(Tank-G)'):
            self.tg_port_var.set(pedal)             # the pedal is there: never stay on COM1 or a Bluetooth port
            return
        want = self._tg_port_device() or self._tg_saved_port
        if not (want and self._tg_select_port(want)):
            self.tg_port_var.set(pedal or (labels[0] if labels else ''))

    def _tg_fill_slots(self):
        api = self._tankg
        used = self._tg_state['presets'] if self._tg_state else {}
        known = self._tg_state is not None
        vals = []
        for n in range(32):
            if n in used:
                vals.append(f'{api.slot_label(n)}    {used[n]}   (in use)')
            else:
                vals.append(f'{api.slot_label(n)}    ' + ('empty' if known else ''))
        keep = self.tg_slot_box.current()
        self.tg_slot_box.configure(values=vals)
        # A slot the user picked by hand stays picked (even an occupied one,
        # which is how you replace a preset); otherwise suggest the first free one.
        if keep < 0 or (known and keep in used and not getattr(self, '_tg_user_picked', False)):
            keep = next((n for n in range(32) if n not in used), 0)
        self.tg_slot_box.current(keep)

    def _tg_set_busy(self, busy, msg=None):
        self._tg_busy = busy
        for b in getattr(self, '_tg_btns', []):
            try: b.configure(state='disabled' if busy else 'normal')
            except tk.TclError: pass
        if msg is not None:
            self._tg_status(msg)
        if not busy:
            try: self.tg_prog.configure(value=0)
            except tk.TclError: pass

    def _tg_status(self, text, bad=False):
        try: self.tg_status_lbl.configure(text=text, fg=RED if bad else FG)
        except tk.TclError: pass
        self._lib_tg_say(text, bad)             # the Library page shows the same line next to its button
        self.say('Tank-G: ' + text, 'bad' if bad else 'info')

    def _tg_logline(self, text):
        try:
            self.tg_log.configure(state='normal')
            self.tg_log.insert('end', text + '\n')
            self.tg_log.see('end')
            self.tg_log.configure(state='disabled')
        except tk.TclError:
            pass

    # reading the pedal -------------------------------------------------
    def _tg_read(self):
        if self._tg_busy:
            return
        dev = self._tg_port_device()
        if not dev:
            self._tg_status('Pick the pedal\'s USB port first (the ⟳ button re-scans).', bad=True)
            self._tg_after_read = None
            return
        self._tg_set_busy(True, 'Reading the pedal…')
        threading.Thread(target=self._tg_read_worker, args=(dev,), daemon=True).start()

    def _tg_read_worker(self, dev):
        try:
            self._tg_q.put(('state', self._tankg.read_state(dev)))
        except Exception as e:
            self._tg_q.put(('err_read', str(e)))
        self._tg_q.put(('done',))

    # footswitch layout ---------------------------------------------------
    def _tg_fs_show(self, layout):
        self._tg_fs_now = layout or ''
        self.tg_fs_var.set(self._tg_fs_now)                     # 'custom' ticks neither button
        self.tg_fs_lbl.configure(text='The pedal has footswitch actions of its own (custom).'
                                 if layout == 'custom' else '')

    def _tg_fs_pick(self, name):
        if self._tg_busy or name == self._tg_fs_now:
            self.tg_fs_var.set(self._tg_fs_now)
            return
        dev = self._tg_port_device()
        what = {'factory': 'Taps pick presets A to D, as the pedal came.',
                'scenes': 'Taps pick scenes A to D. Presets are reached by holding footswitch 1 or 4.'}[name]
        if not dev or not messagebox.askyesno(
                'Tank-G footswitches',
                f'Set the pedal\'s footswitches to {name.title()} and save it on the pedal?\n\n{what}\n\n'
                'Saving also keeps any other unsaved pedal-wide setting (output EQ, high-pass, lights).'):
            self.tg_fs_var.set(self._tg_fs_now)
            if not dev:
                self._tg_status('Pick the pedal\'s USB port first.', bad=True)
            return
        self._tg_fs_start(dev, name, False)

    def _tg_fs_start(self, dev, name, replace_custom):
        self._tg_set_busy(True, 'Setting the footswitches…')
        threading.Thread(target=self._tg_fs_worker, args=(dev, name, replace_custom), daemon=True).start()

    def _tg_fs_worker(self, dev, name, replace_custom):
        try:
            got = self._tankg.set_footswitch_layout(dev, name, replace_custom=replace_custom)
            self._tg_q.put(('fs_custom', dev, name) if got == 'custom' else ('fs', got))
        except Exception as e:
            self._tg_q.put(('err_fs', str(e)))
        self._tg_q.put(('done',))

    def _tg_fs_replace(self):
        """Choosing Scenes would overwrite the player's own footswitch actions: ask first."""
        dev, name = self._tg_fs_ask
        self._tg_fs_ask = None
        if messagebox.askyesno(
                'Replace your footswitch actions?',
                'The pedal holds footswitch actions of your own. Scenes replaces them, and this can\'t be undone '
                'from SoloTone.\n\nReplace them?', icon='warning', default='no'):
            self._tg_fs_start(dev, name, True)
        else:
            self.tg_fs_var.set(self._tg_fs_now)
            self._tg_status('Footswitches left as they were.')

    # sending -----------------------------------------------------------
    def _tg_play(self):
        if self._tg_busy:
            return
        dev = self._tg_port_device()
        if not dev:
            self._tg_status('Pick the pedal\'s USB port first.', bad=True)
            return
        self._tg_start(dev, save=False, slot=None, overwrite=False)

    def _tg_save(self):
        """Save needs to know what is already on the pedal, so it reads first
        and then continues in _tg_confirm_and_send."""
        if self._tg_busy:
            return
        self._tg_after_read = 'save'
        self._tg_read()

    def _tg_confirm_and_send(self):
        api = self._tankg
        n = self.tg_slot_box.current()
        if n < 0:
            self.say('Choose a preset slot first.', 'warn')
            return
        used = self._tg_state['presets']
        name = self._rec_profile_name() if self._current_profile_path else 'SoloTone'
        label = api.slot_label(n)
        if not messagebox.askyesno(
                'Send to the Tank-G',
                f'Save "{name}" as preset {label} on the pedal?\n\n'
                'This replaces whatever is playing on the pedal right now (unsaved edits there are lost) and '
                'writes the capture, the cab IR and the preset to its memory. Nothing already stored is deleted.'):
            return
        overwrite = False
        if n in used:
            if not messagebox.askyesno(
                    'Replace this preset?',
                    f'Preset {label} already holds "{used[n]}".\n\nReplace it with "{name}"? This can\'t be undone.',
                    icon='warning', default='no'):
                return
            overwrite = True
        self._tg_start(self._tg_port_device(), save=True, slot=n, overwrite=overwrite)

    def _tg_start(self, dev, save, slot, overwrite, profile=None):
        self._tg_refresh_sound()
        if profile is None:
            profile = self._gather_profile_dict(self._rec_profile_name() if self._current_profile_path else 'SoloTone')
        try:
            self.tg_log.configure(state='normal'); self.tg_log.delete('1.0', 'end'); self.tg_log.configure(state='disabled')
        except tk.TclError:
            pass
        self._tg_set_busy(True, 'Sending to the pedal…')
        threading.Thread(target=self._tg_send_worker, args=(profile, dev, save, slot, overwrite), daemon=True).start()

    def _tg_send_worker(self, profile, dev, save, slot, overwrite):
        q = self._tg_q
        try:
            self._tankg.send_sound(
                profile, dev, preset_slot=slot, save=save, overwrite_preset=overwrite,
                audio_loader=ir_to_48k_mono,
                log=lambda s: q.put(('log', s)),
                progress=lambda f, s='': q.put(('prog', f, s)))
            q.put(('ok', save, slot))
        except Exception as e:
            q.put(('err_send', str(e)))
        q.put(('done',))

    # main-thread side of the worker queue ------------------------------
    def _tg_poll(self):
        try:
            while True:
                try:
                    item = self._tg_q.get_nowait()
                except queue.Empty:
                    break
                kind = item[0]
                if kind == 'log':
                    self._tg_logline(item[1])
                elif kind == 'prog':
                    self._live_pct = item[1]
                    self.tg_prog.configure(value=item[1] * 100)
                    if getattr(self, '_live_state', 'off') == 'starting':
                        self._live_paint()                 # the top-bar bar and percentage follow every step
                    if item[2]:
                        self._tg_status(item[2] + '…')
                elif kind == 'state':
                    self._tg_state = item[1]
                    s = item[1]
                    self._tg_fill_slots()
                    self._tg_fs_show(s.get('layout'))
                    self._tg_status(f'Connected. {len(s["presets"])} preset(s), {len(s["caps"])} of {s["cap_slots"]} '
                                    f'capture slots and {len(s["irs"])} of {s["ir_slots"]} IR slots in use.')
                elif kind == 'ok':
                    if item[1]:
                        self._tg_status(f'Saved as preset {self._tankg.slot_label(item[2])} on the pedal.')
                        self._tg_user_picked = False        # next suggestion: the next free slot
                        self._tg_logline('Done.')
                        self._tg_reread = True
                    else:
                        self._tg_status('Playing on the pedal (nothing was saved).')
                        self._tg_logline('Done. Nothing was saved to the pedal.')
                elif kind == 'fs':
                    self._tg_fs_show(item[1])
                    self._tg_status(f'Footswitches are now {item[1].title()}, saved on the pedal.')
                elif kind == 'fs_custom':
                    self._tg_fs_ask = item[1:]
                elif kind == 'err_fs':
                    self.tg_fs_var.set(self._tg_fs_now)
                    self._tg_status(item[1], bad=True)
                    messagebox.showerror('Tank-G', item[1])
                elif kind == 'err_read':
                    self._tg_after_read = None
                    self._tg_status(item[1], bad=True)
                elif kind == 'err_send':
                    self._tg_status(item[1], bad=True)
                    self._tg_logline('Failed: ' + item[1])
                    messagebox.showerror('Tank-G', item[1])
                elif kind == 'done':
                    self._tg_set_busy(False)
                    if self._tg_fs_ask:
                        self._tg_fs_replace()
                    elif self._tg_after_read == 'libcopy' and self._tg_state is not None:
                        self._tg_after_read = None
                        self._lib_copy_confirm()
                    elif self._tg_after_read == 'save' and self._tg_state is not None:
                        self._tg_after_read = None
                        self._tg_confirm_and_send()
                    elif self._tg_reread:
                        self._tg_reread = False
                        self._tg_read()
        except tk.TclError:
            pass
        self.after(100, self._tg_poll)

    # ── Tank-G live mode ─────────────────────────────────────
    # SoloTone as the remote of the pedal: the profile is played on the pedal's LIVE chain (nothing is stored in its memory,
    # no preset and no library slot is touched) and from then on every change you make here (a pedal on or off, a knob, the
    # EQ or gains, a scene A to D) is sent as it happens. A different capture, cab IR, chain order, gate or hum filter needs
    # the sound sent again, which happens by itself. Only the serial port is used, no USB audio. The pedal's own footswitches
    # still do what their layout says (the factory layout loads presets, which replaces the live sound).

    def _fork_paint(self, hover=False):
        c = self.fork
        col = '#3fd0c0' if self._tuner_on else (FG if hover else DIM)
        if not getattr(self, '_fork_items', None):                                  # drawn once, then only recoloured
            self._fork_items = (
                c.create_line(9, 4, 9, 13, width=2, capstyle='round'),              # two prongs
                c.create_line(17, 4, 17, 13, width=2, capstyle='round'),
                c.create_arc(9, 8, 17, 18, start=180, extent=180, style='arc', width=2),   # the U at their foot
                c.create_line(13, 18, 13, 23, width=2, capstyle='round'))           # handle
        for i, it in enumerate(self._fork_items):
            c.itemconfigure(it, **({'outline': col} if i == 2 else {'fill': col}))

    def _tuner_toggle(self):
        api = self._tankg
        if api is None:
            return
        on = not self._tuner_on
        try:
            ref = int(self.a4_lbl.cget('text'))
        except (ValueError, tk.TclError):
            ref = 440
        if self._live_state == 'live':
            self._live_q.put(('tuner', on, ref))
        elif self._live_state in ('off', 'error') and not getattr(self, '_tg_busy', False):
            self._tg_refresh_ports()
            dev = self._tg_port_device()
            if not dev or not self.tg_port_var.get().endswith('(Tank-G)'):
                self._live_say('No Tank-G found. Plug it in and close the UltraRig page.', bad=True, short='no Tank-G')
                return

            def run():
                try:
                    api.tuner(dev, on, ref)
                except Exception as e:
                    self._live_ev.put(('tunerr', str(e)))
            threading.Thread(target=run, daemon=True).start()
        else:
            return                                  # sending or stopping: the port is busy
        self._tuner_on = on
        self._fork_paint()

    def _live_toggle(self):
        if self._live_state in ('off', 'error'):
            if self._confirm_live():
                self._live_start()
        elif self._live_state == 'live':
            self._live_stop()

    def _live_say(self, text, bad=False, short=None):
        """The full text goes to the Tank-G tab and the Library; the top bar only has room for a few words (`short`, or a
        pointer to the tab when the message is long)."""
        try:
            if bad or self._live_state != 'live':
                top = short if short is not None else (text if len(text) <= 12 else ('see Settings' if bad else ''))
                self.live_lbl.configure(text=top, fg=RED if bad else FG)
        except (tk.TclError, AttributeError):
            pass
        self._lib_tg_say(text, bad)
        self.say(text, 'bad' if bad else 'info')

    def _live_paint(self):
        st = self._live_state
        label = {'off': 'Go live', 'starting': 'Sending…', 'live': 'LIVE', 'stopping': 'Stopping…', 'error': 'Retry'}[st]
        try:
            if st == 'starting':
                label = 'Sending %d%%' % round(self._live_pct * 100)
            self.live_btn.configure(text=label, fg={'live': '#ff5a5a', 'error': RED}.get(st, FG))
            self.live_lbl.configure(text={'off': '', 'starting': '', 'live': '', 'stopping': '', 'error': 'stopped'}[st],
                                    fg=DIM if st != 'error' else RED)
            bar = self.live_bar
            if st == 'starting':
                if not bar.winfo_ismapped():
                    bar.pack(side='left', padx=(8, 0), before=self.live_lbl)
                bar.delete('all')
                bar.create_rectangle(0, 0, 86 * max(0.0, min(1.0, self._live_pct)), 10, fill='#e0a030', outline='')
            elif bar.winfo_ismapped():
                bar.pack_forget()
            bulb, glow = {'live': ('#ff2a2a', '#5a1414'), 'starting': ('#e0a030', '#4a3410'), 'stopping': ('#e0a030', '#4a3410')
                          }.get(st, ('#3a2024', ''))
            self.live_light.itemconfigure(self._live_bulb, fill=bulb)
            self.live_light.itemconfigure(self._live_glow, fill=glow)
            self.live_light.tag_lower(self._live_glow)
        except (tk.TclError, AttributeError):
            pass

    def _live_sig_now(self):
        """What a live session cannot change on the pedal: the capture, the cab IR, the chain order, the gate and the hum filter."""
        a = self.amp
        return (self._current_nam_path, tuple(self._current_ir_paths), a.ir_active, tuple(a.pedals.order), a.gate_mode,
                round(float(a.gate_thr), 6), bool(a.hum.on), a.hum.base)

    def _live_start(self):
        api = self._tankg
        ok, why = api.available()
        if not ok:
            self._live_say(why, bad=True)
            return
        if getattr(self, '_tg_busy', False):
            return
        # Something has to be set up: an amp capture, or at least one pedal on. A profile with no capture (pedals only) is fine:
        # the pedal then keeps whichever capture it already has loaded.
        pedals_on = any(getattr(self.amp.pedals, f) for f in PEDAL_PROFILE_FIELDS if f.endswith('_on'))
        if not self._current_nam_path and not pedals_on:
            self._live_say('Nothing to play yet: load a profile that has an amp capture or some pedals switched on.', bad=True,
                           short='nothing set')
            return
        if not self._current_nam_path and not self._current_profile_path:
            self._live_say('Load a profile first (or an amp capture): nothing is loaded to play.', bad=True, short='no profile')
            return
        self._tg_refresh_ports()
        dev = self._tg_port_device()
        if not dev or not self.tg_port_var.get().endswith('(Tank-G)'):
            dev = None
            self._live_state = 'error'
            self._live_paint()
            self._live_say('No Tank-G found. Plug it in and close the UltraRig page.', bad=True, short='no Tank-G')
            return
        profile = self._gather_profile_dict(self._rec_profile_name() if self._current_profile_path else 'SoloTone')
        self._live_state = 'starting'
        self._live_pct = 0.0
        self._live_sig, self._live_last, self._live_seen = self._live_sig_now(), (self._scene_snapshot(), self._scene_active), None
        while not self._live_q.empty():
            self._live_q.get_nowait()
        self._live_paint()
        self._tg_set_busy(True, 'Tank-G live mode is on: stop it to use this tab. Sending the sound…')
        self._live_thread = threading.Thread(target=self._live_worker, args=(dev, profile), daemon=True)
        self._live_thread.start()

    def _live_worker(self, dev, profile):
        ses = None
        moved = None
        try:
            ses = self._tankg.LiveSession(dev, audio_loader=ir_to_48k_mono, log=lambda s: self._tg_q.put(('log', s)),
                                          progress=lambda f, s='': self._tg_q.put(('prog', f, s)))
            ses.start(profile)
            self._live_ev.put(('live', dev))
            watch = getattr(ses, 'moved', None)           # notices a footswitch loading another preset on the pedal
            pressed = getattr(ses, 'pressed', None)       # footswitches that pick scenes
            if watch:
                watch()
                if pressed:
                    pressed()
            checked = time.monotonic()
            while True:
                try:
                    item = self._live_q.get(timeout=0.15)
                except queue.Empty:
                    item = None
                # checked when idle, and always before anything is sent: changes must never land on another preset
                if watch and (item is None or item[0] == 'sync') and (item or time.monotonic() - checked >= 0.25):
                    moved = watch()
                    checked = time.monotonic()
                    if moved:
                        self._live_ev.put(('footswitch',) + tuple(moved))
                        break
                    k = pressed() if pressed else None
                    if k is not None:
                        self._live_ev.put(('scene', k))
                if item is None:
                    continue
                while not self._live_q.empty() and item[0] == 'sync':       # only the latest state matters
                    nxt = self._live_q.get_nowait()
                    if nxt[0] != 'sync':
                        ses.sync(item[1])
                    item = nxt
                if item[0] == 'stop':
                    break
                if item[0] == 'tuner':
                    try:
                        ses.tuner(item[1], item[2])
                    except Exception as e:
                        self._live_ev.put(('tunerr', str(e)))
                    continue
                ses.sync(item[1])
        except Exception as e:
            self._live_ev.put(('err', str(e)))
        finally:
            if ses is not None:
                self._live_prev = (dev, getattr(ses, 'prev', None))
                if moved:
                    pass                               # the player chose a preset on the pedal: leave it there
                elif not self._live_restart:           # a restart (new profile, new capture) keeps the live sound until the next one
                    try:                               # leave the pedal on the preset it was on before Go live
                        note = ses.restore()
                        if note:
                            self._live_ev.put(('restored', note))
                    except Exception:
                        pass
                try:
                    ses.close()
                except Exception:
                    pass
            self._live_ev.put(('ended',))

    def _live_restore_async(self):
        dev, prev = getattr(self, '_live_prev', (None, None))
        if not dev or not prev:
            return

        def run():
            try:
                ses = self._tankg.LiveSession(dev)
                ses.prev = prev
                note = ses.restore()
                if note:
                    self._live_ev.put(('restored', note))
            except Exception:
                pass
        threading.Thread(target=run, daemon=True).start()

    def _live_stop(self, restart=False):
        if self._live_state in ('off', 'error'):
            return
        self._live_restart = restart
        self._live_state = 'stopping'
        self._live_paint()
        self._live_q.put(('stop',))

    def _live_tick(self):
        try:
            while True:
                try:
                    ev = self._live_ev.get_nowait()
                except queue.Empty:
                    break
                if ev[0] == 'live':
                    self._live_state = 'live'
                    self._live_paint()
                    self._live_say('Live on ' + ev[1] + '. Nothing is stored on the pedal.')
                    self._tg_status('Tank-G live mode is on: stop it to use this tab.')
                elif ev[0] == 'scene':
                    if self._live_state == 'live':
                        self._scene_select(ev[1])
                elif ev[0] == 'footswitch':
                    self._live_restart = False
                    self._live_state = 'stopping'
                    self._live_paint()
                    slot, name = ev[1], ev[2]
                    where = ('preset %s%s' % (self._tankg.slot_label(slot), " '%s'" % name if name else '')
                             if slot >= 0 else 'its own sound')
                    self._live_moved_note = 'Live stopped: a footswitch put the pedal on %s. It stays there.' % where
                    self._tg_logline(self._live_moved_note)
                elif ev[0] == 'restored':
                    self._tg_logline(ev[1])
                    self.say(ev[1], 'warn' if ev[1].startswith('Could not') else 'ok', 10)
                elif ev[0] == 'tunerr':
                    self._tuner_on = False
                    self._fork_paint()
                    self._live_say('Tuner: ' + ev[1], bad=True)
                elif ev[0] == 'err':
                    self._live_state = 'error'
                    self._live_paint()
                    self._live_say(ev[1], bad=True)
                    self._tg_logline('Live mode stopped: ' + ev[1])
                elif ev[0] == 'ended':
                    failed = self._live_state == 'error'
                    if not failed:
                        self._live_state = 'off'
                    self._tg_set_busy(False)
                    self._live_paint()
                    if failed:
                        self._tg_status('Live mode stopped.', bad=True)
                    elif self._live_restart:
                        self._live_restart = False
                        self._live_start()
                        if self._live_state != 'starting':          # nothing to send (or no pedal): do not leave it on the old sound
                            self._live_restore_async()
                    else:
                        note, self._live_moved_note = getattr(self, '_live_moved_note', None), None
                        self._live_say(note or '', short='footswitch' if note else None)
                        if note:
                            self.say(note, 'warn', 15)
            if self._live_state == 'live':
                if self._live_sig_now() != self._live_sig:
                    self._live_say('New capture, cab or chain: sending the sound again…')
                    self._live_stop(restart=True)
                else:
                    snap = (self._scene_snapshot(), self._scene_active)     # the scene letter too: it lights a footswitch
                    if snap != self._live_last:
                        if snap == self._live_seen:                       # unchanged for one tick: send it
                            self._live_last = snap
                            self._live_q.put(('sync', self._gather_profile_dict(
                                self._rec_profile_name() if self._current_profile_path else 'SoloTone')))
                        self._live_seen = snap
        except tk.TclError:
            pass
        self.after(150, self._live_tick)

    # ── re-amp ───────────────────────────────────────────────

    def _reamp_browse(self):
        start = self._reamp_dir or self._rec_dir or str(self._rec_default_dir())
        if not pathlib.Path(start).is_dir():
            start = str(pathlib.Path.home())
        path = filedialog.askopenfilename(title='Choose a WAV file to re-amp', initialdir=start,
                                          filetypes=[('WAV audio', '*.wav'), ('All files', '*.*')])
        if path:
            self.reamp_src_var.set(path)
            self._reamp_dir = str(pathlib.Path(path).parent)

    def _reamp_use_take(self):
        t = self._rec_selected_take()
        if not t:
            self.say('No takes yet: record something first.', 'warn'); return
        if not t.get('dry'):
            self.say('That take was recorded without the dry track.', 'warn'); return
        self.reamp_src_var.set(t['dry'])

    def _reamp_set_status(self, text, color=DIM):
        try: self.reamp_status_lbl.configure(text=text, fg=color)
        except tk.TclError: pass

    def _reamp_draw_progress(self, frac):
        try:
            c = self.reamp_prog
            c.delete('all')
            w = int(c.winfo_width() or 200); h = int(c.winfo_height() or 18)
            if frac > 0:
                c.create_rectangle(0, 0, int(w * frac), h, fill=ACCENT, outline='')
        except tk.TclError:
            pass

    def _reamp_refresh_result_buttons(self):
        have = bool(self._reamp_result)
        for b in (getattr(self, 'reamp_open_btn', None), getattr(self, 'reamp_reveal_btn', None)):
            if b is not None:
                try: b.configure(state='normal' if have else 'disabled')
                except tk.TclError: pass

    def _reamp_open_result(self):
        if self._reamp_result: open_with_default_app(self._reamp_result)

    def _reamp_reveal_result(self):
        if self._reamp_result: reveal_in_file_manager(self._reamp_result)

    def _reamp_cancel(self):
        job = self._reamp_job
        if job: job['cancel'].set()

    def _reamp_run(self):
        if self._reamp_job is not None:
            return
        src = self.reamp_src_var.get().strip().strip('"')
        if not src or not pathlib.Path(src).is_file():
            self.say('Pick a WAV file to re-amp first.', 'warn')
            return
        data = self._gather_profile_dict('')
        sound = self._rec_profile_name()
        job = dict(cancel=threading.Event(), progress=0.0, done=False, error=None, out=None)
        self._reamp_job = job
        self._reamp_result = None
        self._reamp_refresh_result_buttons()
        self.reamp_go_btn.configure(state='disabled')
        self.reamp_cancel_btn.configure(state='normal')
        self._reamp_set_status('Reading the file…', ACCENT)
        normalize = self.reamp_norm_var.get()
        fallback_dir = pathlib.Path(self._rec_dir) if self._rec_dir else self._rec_default_dir()

        def work():
            try:
                audio, sr = read_audio_mono(src)
                if len(audio) == 0:
                    raise ValueError('The file contains no audio.')
                def prog(f): job['progress'] = f
                res = reamp_render(data, audio, sr, normalize=normalize, progress=prog,
                                   cancel=job['cancel'])
                if res is None:
                    return
                y, sr_out = res
                name = f'{pathlib.Path(src).stem} - {safe_filename(sound)}.wav'
                out = unique_path(pathlib.Path(src).with_name(name))
                try:
                    w = FloatWavWriter(out, sr_out)
                except OSError:               # source folder not writable
                    fallback_dir.mkdir(parents=True, exist_ok=True)
                    out = unique_path(fallback_dir / name)
                    w = FloatWavWriter(out, sr_out)
                try:
                    for i in range(0, len(y), 65536):
                        w.write(y[i:i + 65536])
                finally:
                    w.close()
                job['out'] = str(out)
                job['peak'] = float(np.max(np.abs(y))) if len(y) else 0.0
            except Exception as e:
                job['error'] = str(e) or type(e).__name__
            finally:
                job['done'] = True
        threading.Thread(target=work, daemon=True).start()
        self._reamp_poll()

    def _reamp_poll(self):
        job = self._reamp_job
        if job is None:
            return
        if not job['done']:
            f = job['progress']
            self._reamp_draw_progress(f)
            if f > 0:
                self._reamp_set_status(f'Rendering…  {int(f * 100)}%', ACCENT)
            self.after(100, self._reamp_poll)
            return
        self._reamp_job = None
        try:
            self.reamp_go_btn.configure(state='normal')
            self.reamp_cancel_btn.configure(state='disabled')
        except tk.TclError:
            pass
        if job['error']:
            self._reamp_draw_progress(0)
            self._reamp_set_status(f'Could not re-amp: {job["error"]}', RED)
        elif job['out'] is None:
            self._reamp_draw_progress(0)
            self._reamp_set_status('Cancelled.', DIM)
        else:
            self._reamp_draw_progress(1.0)
            self._reamp_result = job['out']
            pk_db = 20.0 * math.log10(max(1e-7, job.get('peak', 0.0)))
            warn = '  ·  peaks go over 0 dBFS (fine in a 32-bit float file; lower Output Gain if it clips in your DAW)' if pk_db > 0 else ''
            self._reamp_set_status(f'Saved {pathlib.Path(job["out"]).name}  ·  peak {pk_db:+.1f} dBFS{warn}', FG)
            self._reamp_refresh_result_buttons()

    def _tab_looper(self, root):
        # settings bar
        cfg = tk.Frame(root, bg=PANEL); cfg.pack(fill='x', padx=8, pady=8)

        tk.Label(cfg, text='Length:', bg=PANEL, fg=FG, font=(FF,11)).pack(side='left', padx=(10,4))
        self.loop_len_var = tk.StringVar(value='4')
        ttk.Combobox(cfg, textvariable=self.loop_len_var, width=5, state='readonly',
                     values=['1','2','4','5','8','10','16','20','30','60']
                     ).pack(side='left', padx=(0,4))
        tk.Label(cfg, text='s', bg=PANEL, fg=DIM, font=(FF,10)).pack(side='left', padx=(0,12))

        tk.Label(cfg, text='Layers:', bg=PANEL, fg=FG, font=(FF,11)).pack(side='left', padx=(0,4))
        self.loop_layers_var = tk.StringVar(value='3')
        ttk.Combobox(cfg, textvariable=self.loop_layers_var, width=3, state='readonly',
                     values=[str(i) for i in range(1, MAX_LOOP_LAYERS+1)]
                     ).pack(side='left', padx=(0,12))

        tk.Label(cfg, text='Mode:', bg=PANEL, fg=FG, font=(FF,11)).pack(side='left', padx=(0,4))
        self.loop_mode_var = tk.StringVar(value='Manual')
        ttk.Combobox(cfg, textvariable=self.loop_mode_var, width=7, state='readonly',
                     values=['Manual','Auto']).pack(side='left', padx=(0,12))

        # BPM sync button
        ttk.Button(cfg, text='⇄ Sync to BPM',
                   command=self._loop_sync_bpm).pack(side='left', padx=(0,12))

        tk.Label(cfg, text='Layer vol:', bg=PANEL, fg=FG, font=(FF,11)).pack(side='left', padx=(0,4))
        self.loop_vol_var = tk.StringVar(value='80%')
        sl = self._scale(cfg, 0, 100, self._loop_vol_changed, 80, length=90)
        sl.pack(side='left')
        tk.Label(cfg, textvariable=self.loop_vol_var, bg=PANEL, fg=DIM,
                 font=(FF,10), width=5).pack(side='left', padx=4)

        for v in (self.loop_len_var, self.loop_layers_var, self.loop_mode_var):
            v.trace_add('write', lambda *_: self._loop_apply())

        # status
        sf = tk.Frame(root, bg=PANEL); sf.pack(fill='x', padx=8, pady=(0,6))
        self.loop_status_lbl = tk.Label(sf, text='Idle', bg=PANEL, fg=DIM,
                                         font=(FF,15,'bold'), anchor='center')
        self.loop_status_lbl.pack(fill='x', pady=(6,2))
        self.loop_time_lbl = tk.Label(sf, text='', bg=PANEL, fg=DIM,
                                       font=(FF,11), anchor='center')
        self.loop_time_lbl.pack(fill='x')
        self.loop_prog = tk.Canvas(sf, height=22, bg=BG_WELL,
                                    highlightthickness=1, highlightbackground='#2c333b')
        self.loop_prog.pack(fill='x', padx=10, pady=6)
        self.loop_dot_c = tk.Canvas(sf, height=28, bg=PANEL, highlightthickness=0)
        self.loop_dot_c.pack(fill='x', padx=10, pady=(0,8))

        # big rec button
        bf = tk.Frame(root, bg=BG); bf.pack(pady=10)
        self.loop_rec_btn = tk.Button(bf, text='⬤  REC / ARM',
                                       font=(FF,20,'bold'), bg='#d23f3f', fg='white',
                                       activebackground='#e24d4d', activeforeground='white',
                                       relief='flat', bd=0, padx=36, pady=18, cursor='hand2',
                                       command=self._loop_rec)
        self.loop_rec_btn.pack(side='left', padx=12)
        self.loop_stop_btn = tk.Button(bf, text='■  STOP REC',
                                        font=(FF,13,'bold'), bg='#2c333b', fg=FG,
                                        activebackground='#3a4650', activeforeground='white',
                                        relief='flat', bd=0, padx=20, pady=14, cursor='hand2',
                                        highlightthickness=1, highlightbackground='#3a4650',
                                        command=self.looper.stop_record)
        self.loop_stop_btn.pack(side='left', padx=6)

        ctrl2 = tk.Frame(root, bg=BG); ctrl2.pack(pady=4)
        ttk.Button(ctrl2, text='Clear last', command=self._loop_clear_last).pack(side='left', padx=8)
        ttk.Button(ctrl2, text='Clear all',  command=self._loop_clear_all).pack(side='left', padx=8)
        ttk.Button(ctrl2, text='Export Mix…', command=self._loop_export_mix).pack(side='left', padx=8)

        lf = tk.Frame(root, bg=PANEL); lf.pack(fill='x', padx=8, pady=10)
        tk.Label(lf, text='Recorded layers', bg=PANEL, fg=DIM, font=(FF,10)).pack(anchor='w', padx=8, pady=(6,2))
        self.layer_list = tk.Frame(lf, bg=PANEL); self.layer_list.pack(fill='x', padx=8, pady=(0,8))

        self.loop_amp_notice = tk.Label(root,
            text='⚠  Start the amp (top left) to enable the looper',
            bg=BG, fg='#ffd166', font=(FF,10))
        self.loop_amp_notice.pack(pady=4)

        self._loop_apply()

    def _loop_sync_bpm(self):
        """Set loop length to a whole number of bars at the current BPM."""
        try:
            bpm  = int(self.bpm_str.get()) if hasattr(self, 'bpm_str') else self.metro.bpm
            bpm  = max(1, bpm)
            bpm_m = self.metro.bpm_m
            try: bars = int(self.loop_layers_var.get())  # reuse layer count as bar count hint
            except: bars = 1
            secs = round((60.0 / bpm) * bpm_m * bars, 2)
            # find nearest option or use free value by picking closest
            options = [1,2,4,5,8,10,16,20,30,60]
            nearest = min(options, key=lambda x: abs(x - secs))
            self.loop_len_var.set(str(nearest))
            # also set a helpful status
        except Exception as e:
            messagebox.showerror('Sync error', str(e))

    def _loop_apply(self):
        try: secs = float(self.loop_len_var.get())
        except: secs = 4.0
        try: layers = int(self.loop_layers_var.get())
        except: layers = 3
        mode = 'auto' if self.loop_mode_var.get() == 'Auto' else 'manual'
        self.looper.set_loop_length(secs)
        self.looper.set_max_layers(layers)
        self.looper.set_mode(mode)
        self._loop_refresh_list()

    def _loop_vol_changed(self, v):
        self.looper.layer_vol = float(v)/100.0
        self.loop_vol_var.set(f'{int(float(v))}%')

    def _loop_rec(self):
        if not self.amp.running:
            self.say('Start the amp (top left) first.', 'warn')
            return
        self.looper.arm()

    def _loop_clear_last(self):
        self.looper.clear_last(); self._loop_refresh_list()

    def _loop_clear_all(self):
        self.looper.clear_all(); self._loop_refresh_list()

    def _loop_toggle_mute(self, idx):
        self.looper.toggle_mute(idx)
        self._loop_refresh_list()

    def _loop_export_mix(self):
        if self.looper.n_complete == 0:
            self.say('Nothing to export yet: record at least one layer first.', 'warn')
            return
        path = filedialog.asksaveasfilename(
            title='Export Loop Mix', defaultextension='.wav', initialfile='loop_mix.wav',
            filetypes=[('WAV files', '*.wav'), ('All files', '*.*')])
        if not path: return
        try:
            write_wav_mono(path, self.looper.get_mix(), SAMPLE_RATE)
        except Exception as e:
            messagebox.showerror('Export failed', str(e))
            return
        self.say(f'Loop mix saved to {path}', 'ok', 12)

    def _loop_export_layer(self, idx):
        layer = self.looper.get_layer(idx)
        if layer is None:
            return
        path = filedialog.asksaveasfilename(
            title=f'Export Layer {idx+1}', defaultextension='.wav',
            initialfile=f'layer_{idx+1}.wav',
            filetypes=[('WAV files', '*.wav'), ('All files', '*.*')])
        if not path: return
        try:
            write_wav_mono(path, layer, SAMPLE_RATE)
        except Exception as e:
            messagebox.showerror('Export failed', str(e))
            return
        self.say(f'Layer {idx+1} saved to {path}', 'ok', 12)

    def _loop_refresh_list(self):
        for w in self.layer_list.winfo_children(): w.destroy()
        n = self.looper.n_complete
        if n == 0:
            tk.Label(self.layer_list, text='No layers recorded yet.',
                     bg=PANEL, fg=DIM, font=(FF,10)).pack(anchor='w')
            return
        for i in range(n):
            muted = i < len(self.looper.layer_mute) and self.looper.layer_mute[i]
            row = tk.Frame(self.layer_list, bg=PANEL); row.pack(fill='x', pady=1)
            tk.Label(row, text=f'  Layer {i+1}', bg=PANEL, fg=(DIM if muted else ACCENT),
                     font=(FF,10,'bold'), width=10).pack(side='left')
            tk.Label(row, text=f'{self.looper.loop_seconds:.1f}s', bg=PANEL, fg=DIM,
                     font=(FF,10), width=8).pack(side='left')
            bar = tk.Canvas(row, width=120, height=14, bg='#1e252d', highlightthickness=0)
            bar.pack(side='left', padx=6)
            bar.create_rectangle(0, 0, 120, 14, fill=(DIM if muted else ACCENT), outline='')
            tk.Button(row, text=('Unmute' if muted else 'Mute'), font=(FF,9),
                      bg=(RED if muted else '#2c333b'), fg='white' if muted else FG,
                      activebackground='#3a4048', relief='flat', bd=0, padx=8, pady=2,
                      command=lambda idx=i: self._loop_toggle_mute(idx)
                      ).pack(side='left', padx=(10,4))
            ttk.Button(row, text='Export…',
                       command=lambda idx=i: self._loop_export_layer(idx)
                       ).pack(side='left', padx=4)

    @staticmethod
    def _cfg(widget, **kw):
        """configure() only the options that actually changed: re-applying identical values still makes Tk repaint the widget,
        which shows as flicker on X11 when it happens every few milliseconds."""
        try:
            ch = {k: v for k, v in kw.items() if str(widget.cget(k)) != str(v)}
            if ch:
                widget.configure(**ch)
        except tk.TclError:
            pass

    def _poll_looper(self):
        try:
            while True:
                evt, _ = self.looper.event_q.get_nowait()
                if evt in ('layer_done','all_done','rec_start'):
                    self._loop_refresh_list()
        except queue.Empty: pass

        self._cfg(self.loop_status_lbl, text=self.looper.status_text, fg=self.looper.status_color)
        tr = self.looper.time_remaining
        if tr > 0:
            self._cfg(self.loop_time_lbl, text=f'{tr:.1f}s remaining')
        elif self.looper.state == _LS_PLAYING:
            pos = self.looper._play_pos / SAMPLE_RATE
            self._cfg(self.loop_time_lbl, text=f'{pos:.1f}s / {self.looper.loop_seconds:.1f}s')
        else:
            self._cfg(self.loop_time_lbl, text='')

        # progress bar
        frac = self.looper.progress
        c = self.loop_prog
        w = c.winfo_width() or 700; h = c.winfo_height() or 22
        st = self.looper.state
        col = RED if st in (_LS_RECORDING, _LS_OVERDUB) else ACCENT if st == _LS_PLAYING else '#ffd166'
        fw = max(0, int(w * frac))
        # the two canvas items are created once and then only updated: deleting and redrawing them every 80 ms flickers on X11
        if getattr(self, '_loop_prog_items', None) is None or self._loop_prog_size != (w, h, id(c)):
            c.delete('all')
            self._loop_prog_items = (c.create_rectangle(0, 0, 0, h, fill=col, outline='', state='hidden'),
                                     c.create_text(w // 2, h // 2, text='0%', fill=FG, font=(FF, 9)))
            self._loop_prog_size = (w, h, id(c))
        rect, txt = self._loop_prog_items
        if fw:
            c.coords(rect, 0, 0, fw, h)
            c.itemconfigure(rect, fill=col, state='normal')
        else:
            c.itemconfigure(rect, state='hidden')
        c.itemconfigure(txt, text=f'{int(frac*100)}%')

        # layer dots
        dc = self.loop_dot_c
        dw = dc.winfo_width() or 700
        mx = self.looper.max_layers; done = self.looper.n_complete
        active = st in (_LS_RECORDING, _LS_OVERDUB, _LS_COUNTDOWN)
        sig = (dw, mx, done, active, ACCENT, id(dc))
        if sig != getattr(self, '_loop_dot_sig', None):          # only redraw the dots when something about them changed
            self._loop_dot_sig = sig
            dc.delete('all')
            r2, m2 = 10, 16
            gap = (dw-2*m2)/max(1,mx-1) if mx>1 else 0
            for i in range(mx):
                x = m2 + gap*i if mx>1 else dw//2
                if i < done: col2, oc = ACCENT, ACCENT
                elif active and i==done: col2, oc = RED, RED
                else: col2, oc = '#1e252d', '#3a4048'
                dc.create_oval(x-r2,4,x+r2,4+2*r2, fill=col2, outline=oc, width=2)
                dc.create_text(x,4+r2, text=str(i+1), fill=ACCENT_DARK if i<done else DIM, font=(FF,8,'bold'))

        # REC button color
        if st in (_LS_RECORDING, _LS_OVERDUB):
            self._cfg(self.loop_rec_btn, bg='#991111', text='⬤  RECORDING…')
        elif st == _LS_COUNTDOWN:
            self._cfg(self.loop_rec_btn, bg='#aa7700', text='⬤  READY…')
        elif st == _LS_PLAYING and done < self.looper.max_layers \
                and self.loop_mode_var.get() == 'Manual':
            self._cfg(self.loop_rec_btn, bg='#d23f3f', text=f'⬤  REC layer {done+1}')
        else:
            self._cfg(self.loop_rec_btn, bg='#d23f3f', text='⬤  REC / ARM')

        if self.amp.running:
            if self.loop_amp_notice.winfo_manager():
                self.loop_amp_notice.pack_forget()
        elif not self.loop_amp_notice.winfo_manager():
            try: self.loop_amp_notice.pack(pady=4)
            except: pass

        self.after(80, self._poll_looper)

    # ── TAB 4: Metronome ─────────────────────────────────────

    def _tab_metro(self, root):
        top = tk.Frame(root, bg=PANEL); top.pack(fill='x', padx=6, pady=(6,10))

        self.bpm_str = tk.StringVar(value='120')
        row = tk.Frame(top, bg=PANEL); row.pack(pady=14)
        ttk.Button(row, text='－', width=3, command=lambda: self._bpm_nudge(-1)).pack(side='left', padx=6)
        tk.Label(row, textvariable=self.bpm_str, bg=PANEL, fg=ACCENT,
                 font=(FF,46,'bold')).pack(side='left', padx=14)
        ttk.Button(row, text='+', width=3, command=lambda: self._bpm_nudge(1)).pack(side='left', padx=6)
        tk.Label(top, text='BPM  (30–250)', bg=PANEL, fg=DIM, font=(FF,10)).pack()

        self.bpm_slider = self._scale(top, 30, 250, self._bpm_from_slider, 120, length=520)
        self.bpm_slider.pack(pady=(10,4), padx=20, fill='x')

        tap_row = tk.Frame(top, bg=PANEL); tap_row.pack(pady=8)
        ttk.Button(tap_row, text='TAP TEMPO', command=self._tap).pack(side='left', padx=8)
        self.tap_lbl = tk.Label(tap_row, text='', bg=PANEL, fg=DIM, font=(FF,10))
        self.tap_lbl.pack(side='left', padx=8)

        self.dot_canvas = tk.Canvas(root, height=90, bg=BG, highlightthickness=0)
        self.dot_canvas.pack(fill='x', padx=20, pady=6)
        self.dots = []

        ctrl = tk.Frame(root, bg=PANEL); ctrl.pack(fill='x', padx=6, pady=10)

        c1 = tk.Frame(ctrl, bg=PANEL); c1.pack(side='left', expand=True, fill='x', padx=10, pady=10)
        tk.Label(c1, text='Beats / measure', bg=PANEL, fg=FG, font=(FF,11)).pack(anchor='w')
        self.beats_var = tk.IntVar(value=4)
        sp = ttk.Spinbox(c1, from_=1, to=12, textvariable=self.beats_var,
                          width=5, command=self._beats_changed)
        sp.pack(anchor='w', pady=4)
        sp.bind('<FocusOut>', lambda e: self._beats_changed())

        c2 = tk.Frame(ctrl, bg=PANEL); c2.pack(side='left', expand=True, fill='x', padx=10, pady=10)
        tk.Label(c2, text='Subdivision', bg=PANEL, fg=FG, font=(FF,11)).pack(anchor='w')
        self.subdiv_var = tk.StringVar(value='Quarter notes')
        cb = ttk.Combobox(c2, textvariable=self.subdiv_var, state='readonly', width=16,
                           values=['Quarter notes','Eighth notes','Triplets','Sixteenth notes'])
        cb.pack(anchor='w', pady=4)
        cb.bind('<<ComboboxSelected>>', lambda e: self._subdiv_changed())

        c3 = tk.Frame(ctrl, bg=PANEL); c3.pack(side='left', expand=True, fill='x', padx=10, pady=10)
        tk.Label(c3, text='Volume', bg=PANEL, fg=FG, font=(FF,11)).pack(anchor='w')
        vol_sl = self._scale(c3, 0, 100, lambda v: setattr(self.metro, 'volume', float(v)/100.0),
                              70, length=140)
        vol_sl.pack(anchor='w', pady=4)
        self.metro_mute_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(c3, text='Mute  (beat light keeps running)',
                        variable=self.metro_mute_var,
                        command=lambda: setattr(self.metro, 'mute', self.metro_mute_var.get())
                        ).pack(anchor='w', pady=(4,0))

        sr = tk.Frame(root, bg=PANEL); sr.pack(fill='x', padx=6, pady=(0,6))
        tk.Label(sr, text='Sound', bg=PANEL, fg=FG, font=(FF,11)).pack(side='left', padx=(10,8))
        self.sound_var = tk.StringVar(value='Classic Beep')
        scb = ttk.Combobox(sr, textvariable=self.sound_var, values=SOUND_KITS,
                            state='readonly', width=20)
        scb.pack(side='left')
        scb.bind('<<ComboboxSelected>>', lambda e: self.metro.set_kit(self.sound_var.get()))
        ttk.Button(sr, text='▶ Preview', command=self._preview).pack(side='left', padx=10)

        self.start_btn = ttk.Button(root, text='▶  START', style='Go.TButton',
                                     command=self._toggle_metro)
        self.start_btn.pack(pady=16, ipadx=20)

        self._rebuild_dots()

    # ── TAB: Settings ────────────────────────────────────────

    def _tab_settings(self, root):
        items = [('look', 'Window and appearance'), ('keys', 'Keybinds'), ('midi', 'MIDI')]
        if self._tankg is not None:
            items.append(('tankg', 'Tank-G'))
        # The long Keybinds and MIDI mapping lists are built the first time their page is opened, not at start-up.
        self._lazy_rows = {}
        pages = self._stacked_pages(root, items, '_settings_sel', lazy=self._lazy_rows)
        self._settings_pages = pages
        inner = inner_keys = self._scrollable(pages['keys'])
        inner_midi = self._scrollable(pages['midi'])
        inner_look = self._scrollable(pages['look'])
        if 'tankg' in pages:
            self._tab_tankg(pages['tankg'])

        # ── Keybinds ─────────────────────────────────────────
        # Generic keyboard "Learn" mapping — mirrors the MIDI Controller
        # section below field-for-field (KEYBIND_MAPPABLE_TARGETS is
        # MIDI_MAPPABLE_TARGETS with every continuous knob turned into an
        # Up/Down nudge pair, since a keypress is a discrete event, not a
        # knob sweep), so every function mappable to a MIDI controller is
        # also mappable to a keyboard key, in the same chain order.
        kb_sec = self._sec(inner_keys, 'Keybinds')
        tk.Label(kb_sec,
                 text='Click Learn, then press a key. Knobs get an Up/Down '
                      'key pair instead of one key (a keypress nudges, it '
                      "can't sweep like a knob).",
                 bg=PANEL, fg=DIM, font=(FF,9)).pack(anchor='w', padx=10, pady=(6,2))

        step_row = tk.Frame(kb_sec, bg=PANEL); step_row.pack(fill='x', padx=10, pady=(2,6))
        tk.Label(step_row, text='Nudge step size', bg=PANEL, fg=FG,
                 font=(FF,10), width=18, anchor='w').pack(side='left')
        self.nudge_step_var = tk.DoubleVar(value=5.0)
        self.nudge_step_lbl = tk.StringVar(value='5%')
        def _nudge_step_cb(v):
            fv = float(v)
            self.nudge_step_var.set(fv)
            self.nudge_step_lbl.set(f'{fv:.0f}%')
        self.nudge_step_sl = self._scale(step_row, 1, 25, _nudge_step_cb, 5.0, length=220)
        self.nudge_step_sl.pack(side='left', padx=6)
        tk.Label(step_row, textvariable=self.nudge_step_lbl, bg=PANEL, fg=DIM,
                 font=(FF,10), width=6).pack(side='left')

        self.keybind_learn_status = tk.Label(kb_sec, text='', bg=PANEL, fg=DIM, font=(FF,9))
        self.keybind_learn_status.pack(anchor='w', padx=10, pady=(0,6))

        self.keybind_rows = {}
        def _build_kb_rows():
            cur_cat = None
            for t in KEYBIND_MAPPABLE_TARGETS:
                if t['category'] != cur_cat:
                    cur_cat = t['category']
                    tk.Label(kb_sec, text=cur_cat, bg=PANEL, fg=ACCENT,
                             font=(FF,10,'bold')).pack(anchor='w', padx=10, pady=(8,2))
                row = tk.Frame(kb_sec, bg=PANEL); row.pack(fill='x', padx=10, pady=1)
                tk.Label(row, text=t['label'], bg=PANEL, fg=FG, font=(FF,10),
                         width=26, anchor='w').pack(side='left')
                map_lbl = tk.Label(row, text=self._keybind_mapping_text(t['id']), bg=PANEL,
                                    fg=DIM, font=(FF,9), width=12, anchor='w')
                map_lbl.pack(side='left', padx=6)
                self._mini_btn(row, 'Learn', lambda tid=t['id']: self._keybind_start_learn(tid), width_px=58).pack(side='left', padx=2)
                self._mini_btn(row, 'Clear', lambda tid=t['id']: self._keybind_clear(tid), width_px=58).pack(side='left', padx=2)
                self.keybind_rows[t['id']] = map_lbl
        self._lazy_rows['keys'] = _build_kb_rows
        if getattr(self, '_settings_sel', None) == 'keys':           # this page is already showing (a rebuild): build it now
            self._lazy_rows.pop('keys')()

        # ── Window ───────────────────────────────────────────
        win_sec = self._sec(inner_look, 'Window')
        self.always_on_top_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(win_sec, text='Keep window always on top',
                         variable=self.always_on_top_var,
                         command=lambda: self.attributes(
                             '-topmost', self.always_on_top_var.get())
                         ).pack(anchor='w', padx=10, pady=(6,4))

        self.confirm_quit_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(win_sec, text='Confirm before quitting while the amp is running',
                         variable=self.confirm_quit_var
                         ).pack(anchor='w', padx=10, pady=(0,6))

        # ── Appearance ───────────────────────────────────────
        appear_sec = self._sec(inner_look, 'Appearance')
        tk.Label(appear_sec,
                 text='Changing either color rebuilds the whole window '
                      'right away — the tab you’re on stays selected.',
                 bg=PANEL, fg=DIM, font=(FF,9)).pack(anchor='w', padx=10, pady=(6,4))

        accent_row = tk.Frame(appear_sec, bg=PANEL); accent_row.pack(fill='x', padx=10, pady=4)
        tk.Label(accent_row, text='Accent color', bg=PANEL, fg=FG,
                 font=(FF,10), width=14, anchor='w').pack(side='left')
        self.accent_swatch = tk.Label(accent_row, bg=ACCENT, width=4, relief='flat')
        self.accent_swatch.pack(side='left', padx=6)
        ttk.Button(accent_row, text='Choose…', command=self._choose_accent_color).pack(side='left', padx=4)

        bg_row = tk.Frame(appear_sec, bg=PANEL); bg_row.pack(fill='x', padx=10, pady=4)
        tk.Label(bg_row, text='Background color', bg=PANEL, fg=FG,
                 font=(FF,10), width=14, anchor='w').pack(side='left')
        self.bg_swatch = tk.Label(bg_row, bg=BG, width=4, relief='flat')
        self.bg_swatch.pack(side='left', padx=6)
        ttk.Button(bg_row, text='Choose…', command=self._choose_bg_color).pack(side='left', padx=4)

        ttk.Button(appear_sec, text='Reset to Default Theme',
                   command=self._reset_theme).pack(anchor='w', padx=10, pady=(4,8))

        # ── MIDI Controller ────────────────────────────────────
        # Generic CC/note "Learn" mapping — works with any class-compliant
        # USB-MIDI controller (built against an Akai LPD8: 8 pads send
        # Note On/Off, 8 knobs send Control Change), not hardcoded to one
        # device's default CC/note numbers.
        midi_sec = self._sec(inner_midi, 'MIDI Controller')
        if not HAS_MIDI:
            tk.Label(midi_sec,
                     text='python-rtmidi not installed — MIDI control unavailable '
                          '(pip install python-rtmidi, then restart).',
                     bg=PANEL, fg=DIM, font=(FF,10)).pack(anchor='w', padx=10, pady=10)
            return

        dev_row = tk.Frame(midi_sec, bg=PANEL); dev_row.pack(fill='x', padx=10, pady=(8,4))
        tk.Label(dev_row, text='Device:', bg=PANEL, fg=FG, font=(FF,10), width=9).pack(side='left')
        self.midi_port_var = tk.StringVar(value=self.midi_ctrl.port_name or '')
        self.midi_port_box = ttk.Combobox(dev_row, textvariable=self.midi_port_var,
                                           state='readonly', width=32,
                                           values=[])
        # Populated moments later via after(), not synchronously here —
        # see _auto_reconnect_midi()'s docstring for why calling rtmidi
        # during the initial widget build crashes on macOS specifically.
        self.after(0, self._midi_refresh_ports)
        self.midi_port_box.pack(side='left', padx=4)
        self.midi_port_box.bind('<<ComboboxSelected>>', lambda e: self._midi_port_changed())
        ttk.Button(dev_row, text='⟳', width=3, command=self._midi_refresh_ports).pack(side='left', padx=4)
        connected = bool(self.midi_ctrl.port_name)
        self.midi_status_lbl = tk.Label(dev_row,
                                         text=('Connected' if connected else 'Not connected'),
                                         bg=PANEL, fg=(ACCENT if connected else DIM), font=(FF,10))
        self.midi_status_lbl.pack(side='left', padx=10)

        led_row = tk.Frame(midi_sec, bg=PANEL); led_row.pack(fill='x', padx=10, pady=(0,4))
        self.lpd8_led_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(led_row,
                        text='Enable LPD8 mk2 pad LED feedback (experimental — unofficial, '
                             'reverse-engineered SysEx; worst case it just does nothing)',
                        variable=self.lpd8_led_var,
                        command=self._lpd8_led_toggled).pack(anchor='w')

        tk.Label(midi_sec,
                 text='Click Learn, then move a knob or press a pad on your controller.',
                 bg=PANEL, fg=DIM, font=(FF,9)).pack(anchor='w', padx=10, pady=(0,2))
        self.midi_learn_status = tk.Label(midi_sec, text='', bg=PANEL, fg=DIM, font=(FF,9))
        self.midi_learn_status.pack(anchor='w', padx=10, pady=(0,6))

        self.midi_rows = {}
        def _build_midi_rows():
            cur_cat = None
            for t in MIDI_MAPPABLE_TARGETS:
                if t['category'] != cur_cat:
                    cur_cat = t['category']
                    tk.Label(midi_sec, text=cur_cat, bg=PANEL, fg=ACCENT,
                             font=(FF,10,'bold')).pack(anchor='w', padx=10, pady=(8,2))
                row = tk.Frame(midi_sec, bg=PANEL); row.pack(fill='x', padx=10, pady=1)
                tk.Label(row, text=t['label'], bg=PANEL, fg=FG, font=(FF,10),
                         width=24, anchor='w').pack(side='left')
                map_lbl = tk.Label(row, text=self._midi_mapping_text(t['id']), bg=PANEL,
                                    fg=DIM, font=(FF,9), width=12, anchor='w')
                map_lbl.pack(side='left', padx=6)
                self._mini_btn(row, 'Learn', lambda tid=t['id']: self._midi_start_learn(tid), width_px=58).pack(side='left', padx=2)
                self._mini_btn(row, 'Clear', lambda tid=t['id']: self._midi_clear(tid), width_px=58).pack(side='left', padx=2)
                self.midi_rows[t['id']] = map_lbl
        self._lazy_rows['midi'] = _build_midi_rows
        if getattr(self, '_settings_sel', None) == 'midi':           # this page is already showing (a rebuild): build it now
            self._lazy_rows.pop('midi')()

    # ── MIDI controller ──────────────────────────────────────

    def _midi_mapping_text(self, target_id):
        for key, tid in self.midi_mappings.items():
            if tid == target_id:
                kind, num = key
                return f'CC {num}' if kind == 'cc' else f'Note {num}'
        return '—'

    def _midi_refresh_ports(self):
        ports = MidiController.list_ports()
        self.midi_port_box.configure(values=ports)
        if self.midi_port_var.get() not in ports:
            self.midi_port_var.set('')

    def _auto_reconnect_midi(self):
        """Reopen the last-used MIDI port on launch, if any and if it's
        still present. Deliberately run via self.after() from __init__
        rather than synchronously during Tk widget construction — a
        real, macOS-only crash (fatal GIL error inside
        rtmidi.MidiIn().get_ports(), found by this project's GitHub
        Actions CI matrix) only ever happened when a rtmidi call ran
        during the initial build, before Tk's own event loop had
        started; the exact same call works fine moments later, and an
        isolated test with no Tk involved at all never crashed either
        — pointing at some macOS-specific interaction between
        Tkinter's Cocoa runloop bootstrapping and CoreMIDI's own
        runloop expectations during that narrow pre-mainloop window,
        not anything wrong with the rtmidi call itself."""
        if self._midi_last_port and self._midi_last_port in MidiController.list_ports():
            if self.midi_ctrl.open(self._midi_last_port):
                self.midi_port_var.set(self._midi_last_port)
                self.midi_status_lbl.configure(text='Connected', fg=ACCENT)
                self._lpd8_refresh_leds(force=True)

    def _midi_port_changed(self):
        port = self.midi_port_var.get()
        if not port:
            self.midi_ctrl.close()
            self.midi_status_lbl.configure(text='Not connected', fg=DIM)
            self._save_midi_mappings()
            return
        ok = self.midi_ctrl.open(port)
        self.midi_status_lbl.configure(text=('Connected' if ok else 'Failed to open'),
                                        fg=(ACCENT if ok else RED))
        self._save_midi_mappings()
        self._lpd8_refresh_leds(force=True)

    def _midi_start_learn(self, target_id):
        self._midi_learn_target = target_id
        label = MIDI_TARGETS_BY_ID[target_id]['label']
        self.midi_learn_status.configure(
            text=f'Learning "{label}"… move a knob or hit a pad', fg='#ffd166')

    def _midi_clear(self, target_id):
        self.midi_mappings = {k: v for k, v in self.midi_mappings.items() if v != target_id}
        self._refresh_midi_ui()
        self._lpd8_refresh_leds(force=True)
        self._save_midi_mappings()

    def _refresh_midi_ui(self):
        for tid, lbl in getattr(self, 'midi_rows', {}).items():
            lbl.configure(text=self._midi_mapping_text(tid))

    def _poll_midi(self):
        try:
            while True:
                kind, number, value = self.midi_q.get_nowait()
                self._handle_midi_event(kind, number, value)
        except queue.Empty:
            pass
        self.after(15, self._poll_midi)

    def _handle_midi_event(self, kind, number, value):
        key = ('cc', number) if kind == 'cc' else ('note', number)
        try:
            self._lpd8_refresh_leds(force=True)   # any pad/knob activity re-syncs the LEDs
        except Exception:
            pass

        if self._midi_learn_target is not None and kind in ('cc', 'note_on'):
            tid = self._midi_learn_target
            # Drop any existing binding to the same target or the same
            # incoming key, so Learn always leaves a clean 1:1 mapping.
            self.midi_mappings = {k: v for k, v in self.midi_mappings.items()
                                    if v != tid and k != key}
            self.midi_mappings[key] = tid
            self._midi_learn_target = None
            self._refresh_midi_ui()
            self._save_midi_mappings()
            self._lpd8_refresh_leds(force=True)
            kind_word = 'CC' if key[0] == 'cc' else 'Note'
            self.midi_learn_status.configure(
                text=f'Mapped "{MIDI_TARGETS_BY_ID[tid]["label"]}" to {kind_word} {key[1]}',
                fg=ACCENT)
            return

        tid = self.midi_mappings.get(key)
        if tid is None:
            return
        target = MIDI_TARGETS_BY_ID.get(tid)
        if target is None:
            return
        if kind == 'cc' and target['kind'] == 'cc':
            target['action'](self, value / 127.0)
        elif target['kind'] == 'toggle':
            # A quick tap toggles on/off (fires on release, timed against
            # how long the pad was actually held); holding past
            # MIDI_LONG_PRESS_MS instead cycles that pedal's emulation
            # type (if it has one — see PEDAL_MODE_CYCLE) and suppresses
            # the on/off toggle for that press.
            if kind == 'note_on':
                self._midi_arm_toggle(key, tid)
            elif kind == 'note_off':
                self._midi_release_toggle(key, tid)
        elif kind == 'note_on' and target['kind'] == 'trigger':
            target['action'](self, None)
            pad = _lpd8_pad_index_for_note(number)
            if pad is not None:
                self._lpd8_flash_pad(pad)
        # note_off is otherwise ignored — trigger targets act on the press only.

    MIDI_LONG_PRESS_MS = 450

    # ── shared press/hold dispatch ────────────────────────────
    # A "quick tap toggles, holding past MIDI_LONG_PRESS_MS instead cycles
    # the pedal's emulation type" is the same behavior whether the press
    # came from a MIDI pad (note_on/note_off) or a keyboard key
    # (KeyPress/KeyRelease) — these four methods hold that logic once,
    # keyed off whichever `pending` dict the caller passes in
    # (self._midi_pending_press or self._keybind_pending_press), so MIDI
    # and keybinds can never drift into behaving differently.

    def _dispatch_press(self, pending, key, tid, status_label=None):
        self._cancel_pending(pending, key)
        after_id = self.after(self.MIDI_LONG_PRESS_MS,
                               lambda: self._fire_long_press(pending, key, tid, status_label))
        pending[key] = {'timer': after_id, 'fired_long': False}

    def _cancel_pending(self, pending, key):
        pend = pending.pop(key, None)
        if pend and pend['timer'] is not None:
            try: self.after_cancel(pend['timer'])
            except Exception: pass

    def _fire_long_press(self, pending, key, tid, status_label=None):
        pend = pending.get(key)
        if pend is None:
            return
        pend['timer'] = None
        new_val = self._cycle_pedal_mode(tid)
        if new_val is not None:
            # Only suppress the eventual release-toggle when there's
            # actually a mode to cycle to — otherwise a pedal with just
            # one voicing (Compressor, Reverb, Tuner Mute) would go dead
            # on any hold longer than the threshold: the timer fires,
            # cycling does nothing, and the release then does nothing
            # either. With fired_long left False, those pedals just
            # toggle normally on release no matter how long the key/pad
            # was held, same as tapping it.
            pend['fired_long'] = True
            if status_label is not None:
                label = MIDI_TARGETS_BY_ID[tid]['label']
                status_label.configure(text=f'{label}: mode → {new_val}', fg=ACCENT)

    def _dispatch_release(self, pending, key, tid):
        pend = pending.pop(key, None)
        if pend is None:
            return   # e.g. mapping changed mid-press — nothing to release
        if pend['timer'] is not None:
            try: self.after_cancel(pend['timer'])
            except Exception: pass
        if pend['fired_long']:
            return   # already handled as a long press; the release itself does nothing
        MIDI_TARGETS_BY_ID[tid]['action'](self, None)

    def _cycle_pedal_mode(self, tid):
        """Advance the pedal behind `tid` to its next emulation type (see
        PEDAL_MODE_CYCLE) and sync the on-screen control; returns the new
        value, or None if this target has no mode cycle at all."""
        cycle = PEDAL_MODE_CYCLE.get(tid)
        if not cycle:
            return None
        attr, values = cycle
        cur = getattr(self.amp.pedals, attr)
        idx = values.index(cur) if cur in values else -1
        new_val = values[(idx + 1) % len(values)]
        setattr(self.amp.pedals, attr, new_val)
        self._pedal_widget_sync(attr, new_val)
        if attr == 'wah_mode' and hasattr(self, '_wah_refresh_ui'):
            self._wah_refresh_ui()   # show/hide the manual-position vs auto-sweep rows
        return new_val

    def _midi_arm_toggle(self, key, tid):
        self._dispatch_press(self._midi_pending_press, key, tid,
                              getattr(self, 'midi_learn_status', None))

    def _midi_release_toggle(self, key, tid):
        self._dispatch_release(self._midi_pending_press, key, tid)

    def _nudge_cc_target(self, tid, direction):
        """Step any continuous ('cc' kind) mappable target by a fraction
        of its own range, in the given direction — the generic keybind
        (and MIDI pad) alternative to a knob's continuous sweep. Reads
        the target's current value and range via the nudge_getter/
        nudge_range metadata attached to its action (see the _midi_*
        _action factories above) and re-applies through that same
        action(), so a nudge and a knob driving the same target always
        go through identical code."""
        target = MIDI_TARGETS_BY_ID.get(tid)
        if target is None:
            return
        action = target['action']
        getter = getattr(action, 'nudge_getter', None)
        rng = getattr(action, 'nudge_range', None)
        if getter is None or rng is None:
            return
        lo, hi = rng
        if hi == lo:
            return
        step_frac = getattr(self, 'nudge_step_var', None)
        step_frac = (step_frac.get() / 100.0) if step_frac is not None else 0.05
        cur = getter(self)
        norm = (cur - lo) / (hi - lo)
        norm = max(0.0, min(1.0, norm + direction * step_frac))
        action(self, norm)

    def _pedal_widget_sync(self, attr, value):
        """Move the Pedals tab's own control for `attr` to match a value
        that was just set some other way (MIDI, mode-cycling) — a no-op
        if that control isn't currently registered (tab not built yet,
        or this attr has no on-screen widget)."""
        entry = getattr(self, '_pedal_widgets', {}).get(attr)
        if entry is None:
            return
        if entry['kind'] == 'slider':
            self._updating = True
            entry['widget'].set(value)
            self._updating = False
            vv, fmt = entry['val_var'], entry['fmt']
            vv.set(fmt(value) if fmt else f'{value:.2f}')
        elif entry['kind'] == 'radio':
            entry['widget'].set(value)

    def _load_midi_mappings(self):
        self._midi_last_port = None
        try:
            with open(MIDI_MAP_FILE) as f:
                data = json.load(f)
            self._midi_last_port = data.get('port')
            for key_str, tid in data.get('mappings', {}).items():
                if tid not in MIDI_TARGETS_BY_ID:
                    continue
                kind, _, num_str = key_str.partition(':')
                try:
                    self.midi_mappings[(kind, int(num_str))] = tid
                except ValueError:
                    pass
        except Exception:
            pass

    def _save_midi_mappings(self):
        try:
            data = {
                'port': self.midi_ctrl.port_name,
                'mappings': {f'{k[0]}:{k[1]}': v for k, v in self.midi_mappings.items()},
            }
            with open(MIDI_MAP_FILE, 'w') as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass

    # ── LPD8 mk2 pad LED feedback (experimental) ──────────────
    # Recomputes all 8 pads' colors from whatever's currently mapped to a
    # note and pushes them in one SysEx message — driven by the *state*
    # (which pads are mapped, and each toggle target's current on/off
    # value), not by hooking every individual place that state can
    # change, so it stays correct regardless of whether a pedal was
    # flipped by mouse, keybind, MIDI, a Tone Profile load, or a preset
    # load. See the trace_add calls on panic_var/hum_var/ir_blend_on_var/
    # eq_on_var and _update_pedal_led() for what actually triggers a
    # recompute; it's cheap to call speculatively since it no-ops
    # instantly whenever the feature's off, unconnected, or nothing
    # actually changed since the last send.

    def _lpd8_led_toggled(self):
        if self.lpd8_led_var.get():
            self._lpd8_last_colors = None   # force a real send even if colors happen to match
            self._lpd8_refresh_leds(force=True)
        else:
            self._lpd8_send_all_off()

    def _lpd8_send_all_off(self):
        """Release every pad back to black — used when the feature is
        turned off, so it doesn't leave the board stuck on whatever
        colors were showing."""
        if self.midi_ctrl.midi_out is None:
            return
        self.midi_ctrl.send_sysex(_lpd8_mk2_pad_color_sysex([(0, 0, 0)] * 8))
        self._lpd8_last_colors = None

    def _lpd8_pad_target_color(self, tid, on):
        """(r,g,b) 0-255 for a toggle-kind target's pad, given its current
        on/off state. Pedal on/off pads reuse that pedal's own icon color
        (PEDAL_ICON_SPECS) rather than one generic 'on' color, so e.g. the
        Fuzz pad and the Chorus pad light differently, matching the
        Pedals tab's own Pedal Status strip."""
        if not on:
            return (0, 0, 0)
        if tid.startswith('pedal_') and tid.endswith('_on'):
            code = tid[len('pedal_'):-len('_on')]
            spec = PEDAL_ICON_SPECS.get(code)
            if spec:
                return _hex_to_rgb(spec[1])
        if tid in ('panic_mute_all', 'rec_toggle'):
            return _hex_to_rgb(RED)
        return _hex_to_rgb(ACCENT)

    def _lpd8_flash_pad(self, pad_idx):
        """Brief white flash on a trigger-mapped pad (tap tempo, loop
        record, amp start/stop, ...) — trigger targets have no persistent
        on/off state to show, so a flash is the only feedback that makes
        sense for them, same idea as a real footswitch's momentary LED."""
        self._lpd8_flash_until[pad_idx] = time.monotonic() + 0.12
        self._lpd8_refresh_leds(force=True)
        self.after(130, self._lpd8_refresh_leds)

    def _lpd8_refresh_leds(self, force=False):
        if not getattr(self, 'lpd8_led_var', None) or not self.lpd8_led_var.get():
            return
        if self.midi_ctrl.midi_out is None:
            return
        now = time.monotonic()
        colors = [(0, 0, 0)] * 8
        for (kind, num), tid in self.midi_mappings.items():
            if kind != 'note':
                continue
            pad = _lpd8_pad_index_for_note(num)
            if pad is None:
                continue
            target = MIDI_TARGETS_BY_ID.get(tid)
            if target is None:
                continue
            flash_until = self._lpd8_flash_until.get(pad)
            if flash_until and now < flash_until:
                colors[pad] = (255, 255, 255)
                continue
            elif flash_until:
                del self._lpd8_flash_until[pad]
            if target['kind'] == 'toggle':
                getter = getattr(target['action'], 'state_getter', None)
                on = bool(getter(self)) if getter is not None else False
                colors[pad] = self._lpd8_pad_target_color(tid, on)
            elif target['kind'] == 'trigger':
                colors[pad] = (14, 14, 14)   # dim idle glow: mapped but momentary, nothing to show "on"
        if not force and colors == self._lpd8_last_colors:
            return
        self._lpd8_last_colors = colors
        msg = _lpd8_mk2_pad_color_sysex(colors)
        if not self.midi_ctrl.send_sysex(msg):
            # Send failed: the port handle may be stale. Reopen once, retry.
            if self.midi_ctrl.reopen_output():
                self.midi_ctrl.send_sysex(msg)

    LPD8_RESEND_MS = 2000

    def _lpd8_tick(self):
        """Periodically re-send the pad colors, unconditionally, and
        recover a lost output port. The LPD8 mk2's LEDs were spotty — a
        dropped or ignored SysEx message otherwise leaves a pad wrong until
        the next state change, and a re-plugged device leaves the old port
        handle dead. The message is 56 bytes every couple of seconds."""
        try:
            if getattr(self, 'lpd8_led_var', None) and self.lpd8_led_var.get():
                if self.midi_ctrl.midi_out is None and self.midi_ctrl.port_name:
                    self.midi_ctrl.reopen_output()
                self._lpd8_refresh_leds(force=True)
        finally:
            self.after(self.LPD8_RESEND_MS, self._lpd8_tick)

    # ── Keyboard keybinds ─────────────────────────────────────
    # Mirrors the MIDI Controller section just above: a generic "Learn"
    # mapping over KEYBIND_MAPPABLE_TARGETS instead of a single
    # hardcoded Wah nudge. Saved into the session file (not a Tone
    # Profile) since a keyboard layout is a property of the player's
    # setup, not of a particular sound — see _save_session/_load_session.

    def _keybind_mapping_text(self, target_id):
        for key, tid in self.keybind_mappings.items():
            if tid == target_id:
                return key
        return '—'

    def _keybind_start_learn(self, target_id):
        self._keybind_learn_target = target_id
        label = KEYBIND_TARGETS_BY_ID[target_id]['label']
        self.keybind_learn_status.configure(
            text=f'Learning "{label}"… press a key', fg='#ffd166')

    def _keybind_clear(self, target_id):
        self.keybind_mappings = {k: v for k, v in self.keybind_mappings.items() if v != target_id}
        self._refresh_keybind_ui()
        self._save_session()

    def _refresh_keybind_ui(self):
        for tid, lbl in getattr(self, 'keybind_rows', {}).items():
            lbl.configure(text=self._keybind_mapping_text(tid))

    def _on_key_press(self, event):
        if isinstance(event.widget, (tk.Entry, ttk.Entry, tk.Spinbox, ttk.Spinbox)):
            return   # a text field (IR label, BPM spinbox) is typing, not a keybind
        keysym = event.keysym
        if keysym in KEY_MODIFIER_KEYSYMS:
            return

        if self._keybind_learn_target is not None:
            tid = self._keybind_learn_target
            # Drop any existing binding to the same target or the same
            # incoming key, so Learn always leaves a clean 1:1 mapping.
            self.keybind_mappings = {k: v for k, v in self.keybind_mappings.items()
                                      if v != tid and k != keysym}
            self.keybind_mappings[keysym] = tid
            self._keybind_learn_target = None
            self._refresh_keybind_ui()
            self._save_session()
            label = KEYBIND_TARGETS_BY_ID[tid]['label']
            self.keybind_learn_status.configure(
                text=f'Mapped "{label}" to {keysym}', fg=ACCENT)
            return

        if keysym in self._keys_down:
            return   # OS key-repeat while held — act once per physical press
        tid = self.keybind_mappings.get(keysym)
        if tid is None:
            return
        target = KEYBIND_TARGETS_BY_ID.get(tid)
        if target is None:
            return
        self._keys_down.add(keysym)
        if target['kind'] == 'toggle':
            self._dispatch_press(self._keybind_pending_press, keysym, tid,
                                  getattr(self, 'keybind_learn_status', None))
        elif target['kind'] == 'trigger':
            target['action'](self, None)

    def _on_key_release(self, event):
        keysym = event.keysym
        self._keys_down.discard(keysym)
        tid = self.keybind_mappings.get(keysym)
        if tid is None:
            return
        target = KEYBIND_TARGETS_BY_ID.get(tid)
        if target is not None and target['kind'] == 'toggle':
            self._dispatch_release(self._keybind_pending_press, keysym, tid)

    def _set_bpm(self, val):
        val = int(max(30, min(250, val)))
        self.metro.bpm = val
        self.bpm_str.set(str(val))
        self._updating = True
        self.bpm_slider.set(val)
        self._updating = False

    def _bpm_nudge(self, d):
        cur = int(self.bpm_str.get()) if self.bpm_str.get().isdigit() else 120
        self._set_bpm(cur + d)

    def _bpm_from_slider(self, v):
        val = int(max(30, min(250, round(float(v)))))
        self.metro.bpm = val
        self.bpm_str.set(str(val))

    def _tap(self):
        if not hasattr(self, '_taps'): self._taps = []
        now = time.perf_counter()
        if self._taps and now - self._taps[-1] > 2.5: self._taps.clear()
        self._taps.append(now)
        if len(self._taps) > 5: self._taps.pop(0)
        if len(self._taps) >= 2:
            bpm = round(60.0 / float(np.mean(np.diff(self._taps))))
            self._set_bpm(bpm)
            self.tap_lbl.configure(text=f'≈ {bpm} BPM')
        else:
            self.tap_lbl.configure(text='tap again…')

    def _beats_changed(self):
        try: n = max(1, min(12, int(self.beats_var.get())))
        except: return
        self.metro.bpm_m = n; self._rebuild_dots()

    def _subdiv_changed(self):
        self.metro.subdiv = {'Quarter notes':1,'Eighth notes':2,
                              'Triplets':3,'Sixteenth notes':4}.get(self.subdiv_var.get(), 1)

    def _preview(self):
        if sd is None: return
        k = self.metro.sounds; g = self.metro.volume
        wave = np.concatenate([k['accent']*g,
                               np.zeros(int(SAMPLE_RATE*.15),dtype=np.float32),
                               k['main']*g,
                               np.zeros(int(SAMPLE_RATE*.12),dtype=np.float32),
                               k['sub']*g])
        sd.stop(); sd.play(wave, SAMPLE_RATE)

    def _rebuild_dots(self):
        self.dot_canvas.delete('all'); self.dots = []
        n = self.metro.bpm_m
        self.update_idletasks()
        w = self.dot_canvas.winfo_width() or 640
        r, m = 16, 40
        sp = (w-2*m)/max(1,n-1) if n>1 else 0
        for i in range(n):
            x = m + (sp*i if n>1 else (w-2*m)/2)
            col = RED if i==0 else '#3a4048'
            self.dots.append(self.dot_canvas.create_oval(x-r,29,x+r,61,fill=col,outline=''))

    def _flash(self, bi):
        if bi < len(self.dots):
            for i,d in enumerate(self.dots):
                self.dot_canvas.itemconfig(d, fill=RED if i==0 else '#3a4048')
            self.dot_canvas.itemconfig(self.dots[bi], fill='#ffd166' if bi==0 else ACCENT)
        # Persistent beat light in the footer — updates regardless of
        # which tab is showing, and regardless of the Metronome tab's own
        # dot strip existing, so it works as a silent visual click track.
        self.beat_light.itemconfig(self._beat_light_oval,
                                    fill='#ffd166' if bi==0 else ACCENT)
        self.after(90, self._dim_beat_light)

    def _dim_beat_light(self):
        self.beat_light.itemconfig(self._beat_light_oval, fill='#2c333b')

    def _toggle_metro(self):
        if self.metro.running:
            self.metro.stop(); self.start_btn.configure(text='▶  START')
        else:
            self.metro.start(); self.start_btn.configure(text='■  STOP')

    def _poll_beats(self):
        try:
            while True: self._flash(self.beat_q.get_nowait())
        except queue.Empty: pass
        self.after(20, self._poll_beats)

    # ── footer tuner ─────────────────────────────────────────

    def _nudge_a4(self, d):
        v = max(430, min(450, int(round(self.a4.get())) + d))
        self.a4.set(v); self.a4_lbl.configure(text=str(v))

    def _toggle_pitch_pipe(self, idx):
        """Pitch pipe notes now toggle: clicking the note that's already
        sounding stops it (the reported bug — clicking a note again used to
        just restart the same tone, with no way to tell it was still
        playing or to silence it short of the separate Stop tone button)."""
        if self.pp_playing_idx == idx:
            self.tone.stop()
            self.pp_playing_idx = None
        else:
            freq = self.a4.get() * (2 ** ((idx - 9) / 12.0))
            self.tone.play(freq)
            self.pp_playing_idx = idx
        self._refresh_pitch_pipe_buttons()

    def _stop_pitch_pipe(self):
        self.tone.stop()
        self.pp_playing_idx = None
        self._refresh_pitch_pipe_buttons()

    def _refresh_pitch_pipe_buttons(self):
        for i, b in enumerate(self.pp_buttons):
            b.configure(bg=(ACCENT if i == self.pp_playing_idx else '#1e252d'),
                        fg=(BG if i == self.pp_playing_idx else FG))

    def _show_about(self):
        recent = '\n'.join(
            f'  [{cat:8s}] build {b:>3d}  {date}\n    {desc[:72]}'
            for b, date, cat, desc in CHANGELOG[:8]
        )
        messagebox.showinfo(
            f'SoloTone  v{VERSION_FULL}',
            f'SoloTone — Guitar Amp · Pedals · Looper · Tuner · Metronome\n'
            f'Version {VERSION_FULL}\n\n'
            f'Recent changes:\n{recent}\n\n'
            f'MIT License — Jason S. Gagnon  2026'
        )

    def _toggle_tuner(self):
        if self.tuner.running:
            self.tuner.stop(); self.tuner_btn.configure(text='🎤 START')
            self.foot_status.configure(text='Tuner stopped')
        else:
            if sd is None: messagebox.showerror('No audio','PortAudio not available.'); return
            try: self.tuner.start()
            except Exception as e: messagebox.showerror('Mic error', str(e)); return
            self.tuner_btn.configure(text='■ STOP')
            self.foot_status.configure(text='Listening…')

    def _draw_gauge(self, cents):
        c = self.gauge_c
        w = int(c.cget('width')); h = int(c.cget('height'))        # the canvas's own size (winfo_* is 1 until it is on screen)
        cx, cy = w//2, h-4
        r = min(cx-6, cy+20)
        key = (w, h, ACCENT, id(c))
        if getattr(self, '_gauge_key', None) != key:               # the dial is drawn once; only the needle moves (no flicker)
            c.delete('all')
            c.create_arc(cx-r,cy-r,cx+r,cy+r, start=20,extent=140, style='arc', outline='#34404a', width=8)
            c.create_arc(cx-r,cy-r,cx+r,cy+r, start=85,extent=10, style='arc', outline=ACCENT, width=8)
            self._gauge_needle = c.create_line(cx, cy, cx, cy-(r-6), fill=ACCENT, width=3, capstyle='round')
            self._gauge_hub = c.create_oval(cx-4,cy-4,cx+4,cy+4, fill=ACCENT, outline='')
            self._gauge_key, self._gauge_last = key, None
        cc = max(-50, min(50, cents or 0))
        if self._gauge_last == cc:
            return
        self._gauge_last = cc
        ang = math.radians(90 - (cc/50)*70)
        col = ACCENT if abs(cc)<5 else ('#ffd166' if abs(cc)<20 else RED)
        c.coords(self._gauge_needle, cx, cy, cx+(r-6)*math.cos(ang), cy-(r-6)*math.sin(ang))
        c.itemconfigure(self._gauge_needle, fill=col)
        c.itemconfigure(self._gauge_hub, fill=col)

    def _apply_instrument(self, is_bass):
        """Point the tuning dropdown at the right preset list, and retune
        the autocorrelation pitch detector for bass's much lower range.
        Three changes, not just the obvious one: lowering fmin to 24 Hz
        (a 5-string low B is ~30.9 Hz) turned out not to be enough on its
        own — measured directly, a low B synthesized with realistic
        harmonic content still failed to detect at the default fmax of
        1500 Hz, because autocorrelation stays highly self-correlated at
        very short lags for a signal this much slower than fmax allows,
        and that near-zero-lag plateau outscored the true-period peak.
        Lowering fmax to 600 Hz (still comfortably above every open bass
        string, up to several frets fretted) shrinks the search window
        past that plateau and fixed it in testing. The analysis window
        also needs lengthening to match the lower floor — at the
        guitar-sized buffer, that low B gets under 7 full cycles, thinner
        margin than the ~10-15 cycles the buffer size was originally
        chosen to give lower guitar strings. Returns the tuning dict now
        in effect."""
        tunings = BASS_TUNINGS if is_bass else GUITAR_TUNINGS
        self._tuning_values = list(tunings.keys())
        self.tuner.fmin = 24.0 if is_bass else 40.0
        self.tuner.fmax = 600.0 if is_bass else 1500.0
        new_buf_len = 16384 if is_bass else 12288
        if len(self.tuner.buf) != new_buf_len:
            with self.tuner.lock:
                self.tuner.buf = np.zeros(new_buf_len, dtype=np.float32)
                self.tuner._hist.clear()
        return tunings

    def _instrument_changed(self):
        is_bass = self.instrument_var.get() == 'bass'
        tunings = self._apply_instrument(is_bass)
        if self.tuning_var.get() not in tunings:
            self.tuning_var.set(next(iter(tunings)))
        self._reset_string_highlights()

    def _restore_tuning(self, name):
        """Set the tuning preset (from a session or profile), switching
        the Guitar/Bass instrument toggle to match first if needed — a key
        present in both dicts (just 'None (chromatic)' today) is treated
        as guitar, since that's the one that existed before bass tunings
        did."""
        if name not in ALL_TUNINGS:
            return
        is_bass = name in BASS_TUNINGS and name not in GUITAR_TUNINGS
        self.instrument_var.set('bass' if is_bass else 'guitar')
        self._apply_instrument(is_bass)
        self.tuning_var.set(name)
        self._reset_string_highlights()

    def _reset_string_highlights(self):
        """Relabel the string boxes from the current tuning preset, showing
        only as many boxes as that tuning has strings — 4 for bass, 5 for
        5-string bass, 6 for guitar — instead of always all six. Every box
        is unpacked and only the needed ones re-packed in order, so the
        left-to-right order stays correct no matter which tunings (and
        string counts) were selected before this one."""
        tuning_name = self.tuning_var.get()
        tuning = ALL_TUNINGS.get(tuning_name)
        use_flats = tuning_name in GUITAR_TUNING_USE_FLATS
        for box in self.str_boxes:
            box.pack_forget()
        if tuning:
            n = len(tuning)
            str_num = [str(n - i) for i in range(n)]
            for i in range(n):
                box, lbl = self.str_boxes[i], self.str_labels[i]
                note, octave = tuning[i]
                if use_flats:
                    note = NOTE_NAMES_FLAT[NOTE_NAMES.index(note)]
                lbl.configure(text=f"{str_num[i]}\n{note}{octave}",
                               fg=DIM, bg='#1a2128')
                box.configure(bg='#1a2128', highlightbackground='#2c333b')
                box.pack(side='left', padx=2)
        self.str_cents_lbl.configure(text='')
        self._tn_idx = None; self._tn_cand = None; self._tn_cand_n = 0
        self._apply_tuner_range()

    def _clear_string_readout(self):
        for box, lbl in zip(self.str_boxes, self.str_labels):
            box.configure(bg='#1a2128', highlightbackground='#2c333b')
            lbl.configure(bg='#1a2128', fg=DIM)
        self.str_cents_lbl.configure(text='')

    def _tuner_colors(self, cents):
        """(background, highlight, text) for how far off a string is."""
        if abs(cents) < 5:
            return ACCENT_DIM, ACCENT, ACCENT
        if abs(cents) < 20:
            return '#332800', '#ffd166', '#ffd166'
        return '#2d1010', RED, RED

    def _show_string_readout(self, str_idx, cents):
        """Highlight one string box and show how far it is from its target."""
        self._clear_string_readout()
        tuning = ALL_TUNINGS.get(self.tuning_var.get())
        if not tuning or str_idx is None or str_idx >= len(self.str_boxes):
            return
        bg_col, hl_col, fg_col = self._tuner_colors(cents)
        self.str_boxes[str_idx].configure(bg=bg_col, highlightbackground=hl_col)
        self.str_labels[str_idx].configure(bg=bg_col, fg=fg_col)
        dir_arrow = '▲' if cents > 0 else ('▼' if cents < 0 else '')
        self.str_cents_lbl.configure(
            text=f"str {len(tuning) - str_idx}  {cents:+.0f}¢ {dir_arrow}", fg=fg_col)

    def _apply_tuner_range(self):
        """Search only the range the selected tuning can produce: that
        stops harmonics and noise being reported as notes. Chromatic mode
        keeps the wide per-instrument range."""
        tm = GUITAR_TUNING_MIDI.get(self.tuning_var.get())
        if tm:
            self.tuner.fmin, self.tuner.fmax = tuning_search_range(tm, self.a4.get())
        else:
            is_bass = self.instrument_var.get() == 'bass'
            self.tuner.fmin = 24.0 if is_bass else 40.0
            self.tuner.fmax = 600.0 if is_bass else 1500.0
        self.tuner._hist.clear()

    def _tuner_snap(self, freq, tuning_midi):
        """Pick which string a detected pitch belongs to, steadily: once a
        string is showing, a different one only takes over after it wins
        three readings in a row (~0.3 s), so a stray overtone or the pluck
        transient can't flick the display around. Returns (idx, cents), the
        string 'hold' while a challenger is still being confirmed, or None
        when there is no pitch."""
        if freq is None:
            self._tn_silent += 1
            if self._tn_silent > 8:                  # ~0.7 s of nothing: forget the string
                self._tn_idx = None; self._tn_cand = None; self._tn_cand_n = 0
            return None
        self._tn_silent = 0
        idx, cents = closest_string_folded(freq, tuning_midi, self.a4.get())
        if self._tn_idx is None or idx == self._tn_idx:
            self._tn_idx = idx; self._tn_cand = None; self._tn_cand_n = 0
            return idx, cents
        if idx == self._tn_cand:
            self._tn_cand_n += 1
        else:
            self._tn_cand, self._tn_cand_n = idx, 1
        if self._tn_cand_n >= 3:
            self._tn_idx = idx; self._tn_cand = None; self._tn_cand_n = 0
            return idx, cents
        return 'hold'

    def _tuner_show(self, name, freq, cents):
        self.foot_note.configure(text=name)
        self.foot_freq.configure(text=f"{freq:.1f} Hz")
        self.foot_cents.configure(text=f"{cents:+.0f}¢")
        self._draw_gauge(max(-50, min(50, cents)))
        if abs(cents) < 5:
            self.foot_status.configure(text='In tune ✓', fg=ACCENT)
        else:
            self.foot_status.configure(text='sharp ▲' if cents > 0 else 'flat ▼', fg=DIM)

    def _tuner_update(self):
        """One tuner refresh. With a tuning selected the reading snaps to
        that tuning's strings (E when you play E, however far off); with
        'None (chromatic)' it shows the raw nearest note."""
        if not self.tuner.running:
            return
        freq = self.tuner.pitch()
        tuning_name = self.tuning_var.get()
        tuning = ALL_TUNINGS.get(tuning_name)
        if tuning:
            snap = self._tuner_snap(freq, GUITAR_TUNING_MIDI[tuning_name])
            if snap == 'hold':
                return
            if snap is None:
                self.foot_status.configure(text='Listening… (play a string)', fg=DIM)
                if self._tn_idx is None:
                    self._clear_string_readout()
                return
            idx, cents = snap
            note, octave = tuning[idx]
            if tuning_name in GUITAR_TUNING_USE_FLATS:
                note = NOTE_NAMES_FLAT[NOTE_NAMES.index(note)]
            self._tuner_show(f"{note}{octave}", freq, cents)
            self._show_string_readout(idx, cents)
            return
        tr = TRANSPOSITIONS.get(self.trans_var.get(), 0)
        r  = analyze_pitch(freq, a4=self.a4.get(), transpose=tr)
        if r:
            self._tuner_show(f"{r['name']}{r['octave']}", r['freq'], r['cents'])
        else:
            self.foot_status.configure(text='Listening… (play a note)', fg=DIM)
        self._clear_string_readout()

    def _poll_tuner(self):
        self._tuner_update()
        self.after(90, self._poll_tuner)

    # ── session persistence ───────────────────────────────────

    def _load_session(self):
        try:
            with open(SESSION_FILE) as f:
                s = json.load(f)
            if 'bpm' in s:       self._set_bpm(s['bpm'])
            if 'beats' in s:     self.beats_var.set(s['beats']); self._beats_changed()
            if 'subdiv' in s:    self.subdiv_var.set(s['subdiv']); self._subdiv_changed()
            if 'sound' in s:     self.sound_var.set(s['sound']); self.metro.set_kit(s['sound'])
            if 'metro_mute' in s:
                self.metro_mute_var.set(bool(s['metro_mute']))
                self.metro.mute = self.metro_mute_var.get()
            if 'tuner_open' in s:
                self._tuner_panel_set(bool(s['tuner_open']))
            rp = s.get('recent_profiles')
            self._recent_profiles = [r for r in rp if isinstance(r, str)][:10] if isinstance(rp, list) else []
            self._tg_saved_port = s.get('tankg_port')
            if self._tg_saved_port and hasattr(self, 'tg_port_box'):
                self._tg_select_port(self._tg_saved_port)
            if 'a4' in s:        self.a4.set(s['a4']); self.a4_lbl.configure(text=str(int(s['a4'])))
            if 'transpose' in s: self.trans_var.set(s['transpose'])
            if 'loop_len' in s:  self.loop_len_var.set(s['loop_len'])
            if 'loop_layers' in s: self.loop_layers_var.set(s['loop_layers'])
            if 'loop_mode' in s: self.loop_mode_var.set(s['loop_mode'])
            if 'tuning' in s: self._restore_tuning(s['tuning'])
            if 'master_db' in s and hasattr(self, 'master_sl'):
                m = min(max(float(s['master_db']), MASTER_RANGE_DB[0]), MASTER_RANGE_DB[1])
                self.amp.master_gain = 10 ** (m / 20.0)
                self._set_knob(self.master_sl, self.master_val, m, f'{m:+.1f} dB')
            if 'pedal_order' in s:
                order = normalize_order(s['pedal_order'])
                if order is not None:
                    self.amp.pedals.order = order
                    self._relayout_pedals()
            if 'ir_labels' in s:
                for i, lbl in enumerate(s['ir_labels'][:MAX_IR_SLOTS]):
                    self.ir_label_vars[i].set(lbl)
            if 'blocksize' in s and str(s['blocksize']) in ('256','512','1024','2048'):
                self.bs_var.set(str(s['blocksize']))
            self._restore_saved_devices(s)
            if 'keybind_mappings' in s and isinstance(s['keybind_mappings'], dict):
                for keysym, tid in s['keybind_mappings'].items():
                    if tid in KEYBIND_TARGETS_BY_ID:
                        self.keybind_mappings[keysym] = tid
                self._refresh_keybind_ui()
            if 'nudge_step_pct' in s:
                fv = float(s['nudge_step_pct'])
                self.nudge_step_var.set(fv); self.nudge_step_lbl.set(f'{fv:.0f}%')
                self._updating = True; self.nudge_step_sl.set(fv); self._updating = False
            if 'always_on_top' in s:
                self.always_on_top_var.set(bool(s['always_on_top']))
                self.attributes('-topmost', self.always_on_top_var.get())
            if 'confirm_quit' in s: self.confirm_quit_var.set(bool(s['confirm_quit']))
            if 'lpd8_led_on' in s and hasattr(self, 'lpd8_led_var'):
                self.lpd8_led_var.set(bool(s['lpd8_led_on']))
                self._lpd8_refresh_leds(force=True)
            if isinstance(s.get('rec_dir'), str) and s['rec_dir']:
                self._rec_dir = s['rec_dir']
                self._rec_refresh_dir_label()
            if 'rec_dry' in s:     self.rec_dry_var.set(bool(s['rec_dry']))
            if 'rec_loop' in s:    self.rec_loop_var.set(bool(s['rec_loop']))
            if 'reamp_norm' in s:  self.reamp_norm_var.set(bool(s['reamp_norm']))
            if isinstance(s.get('reamp_dir'), str) and s['reamp_dir']:
                self._reamp_dir = s['reamp_dir']
            if 'last_nam_dir' in s and s['last_nam_dir'] and pathlib.Path(s['last_nam_dir']).is_dir():
                self._last_nam_dir = s['last_nam_dir']
            if 'last_ir_dir' in s and s['last_ir_dir'] and pathlib.Path(s['last_ir_dir']).is_dir():
                self._last_ir_dir = s['last_ir_dir']
            # Restore NAM and IR paths — done after UI is ready via after()
            self._pending_session = s
        except Exception:
            self._pending_session = {}
            pass  # no session file yet, or corrupt — just use defaults

    def _restore_file_paths(self):
        """Called once after startup to reload NAM and IR files from the last session.
        Uses silent=True so missing files produce a single summary warning rather
        than one dialog per file."""
        s = getattr(self, '_pending_session', {})
        if not s:
            self._mark_profile_clean(); return
        # The profile that was open last time comes back as a whole, as long as its file is still there and readable.
        pp = s.get('profile_path')
        if isinstance(pp, str) and pathlib.Path(pp).is_file():
            try:
                with open(pp) as f:
                    pdata = json.load(f)
                if isinstance(pdata, dict) and 'solotone_profile' in pdata:
                    self._last_profile_dir = str(pathlib.Path(pp).parent)
                    self._apply_profile(pdata, pp)
                    return
            except Exception:
                pass          # unreadable: fall back to the loose amp/IR files below
        missing = []

        # NAM
        nam_path = s.get('nam_path')
        if nam_path:
            if pathlib.Path(nam_path).exists():
                self._load_nam_from_path(nam_path, silent=True)
            else:
                missing.append(f'NAM: {nam_path}')

        # IRs
        ir_paths = s.get('ir_paths', [None]*MAX_IR_SLOTS)
        for idx, path in enumerate(ir_paths[:MAX_IR_SLOTS]):
            if path:
                if pathlib.Path(path).exists():
                    self._load_ir_from_path(idx, path, silent=True)
                else:
                    missing.append(f'IR slot {idx+1}: {path}')

        # Restore active IR selection (after slots are loaded)
        ir_active = s.get('ir_active', -1)
        if isinstance(ir_active, int) and -1 <= ir_active < MAX_IR_SLOTS:
            self.amp.ir_active = ir_active
            self.ir_active_var.set(ir_active)

        # Single warning for all missing files
        if missing:
            missing_str = '\n'.join(f'  • {m}' for m in missing)
            messagebox.showwarning(
                'Files not found',
                f'The following files from your last session could not be found:\n\n'
                f'{missing_str}\n\n'
                f'They may have been moved or deleted. Load them manually from the Amp page on the Rig tab.'
            )
        self._mark_profile_clean()

    def _save_session(self):
        try:
            s = {
                'bpm':         self.metro.bpm,
                'beats':       self.metro.bpm_m,
                'subdiv':      self.subdiv_var.get(),
                'sound':       self.sound_var.get(),
                'metro_mute':  self.metro_mute_var.get(),
                'a4':          self.a4.get(),
                'transpose':   self.trans_var.get(),
                'loop_len':    self.loop_len_var.get(),
                'loop_layers': self.loop_layers_var.get(),
                'loop_mode':   self.loop_mode_var.get(),
                'ir_labels':   [v.get() for v in self.ir_label_vars],
                'blocksize':   self.bs_var.get(),
                'tuning':      self.tuning_var.get(),
                'master_db':   20.0 * math.log10(max(1e-9, self.amp.master_gain)),
                'rec_dir':     self._rec_dir,
                'rec_dry':     self.rec_dry_var.get(),
                'rec_loop':    self.rec_loop_var.get(),
                'reamp_norm':  self.reamp_norm_var.get(),
                'reamp_dir':   self._reamp_dir,
                'pedal_mute':  self.amp.pedals.mute,
                'pedal_order': self.amp.pedals.order,
                'dly_link':    self.dly_link_var.get(),
                'dly_note':    self.dly_note_var.get(),
                'muff_tone':   self.muff_tone_var.get(),
                'nam_path':    self._current_nam_path,
                'profile_path': self._current_profile_path,
                'tuner_open': getattr(self, '_tuner_open', True),
                'recent_profiles': list(getattr(self, '_recent_profiles', [])),
                'ir_paths':    self._current_ir_paths,
                'ir_active':   self.amp.ir_active,
                'last_nam_dir': self._last_nam_dir,
                'last_ir_dir':  self._last_ir_dir,
                'keybind_mappings': dict(self.keybind_mappings),
                'nudge_step_pct':   self.nudge_step_var.get(),
                'section_collapsed': self._section_collapsed,
                'pedal_panel': {'open': list(getattr(self, '_insp_open', [])), 'sel': getattr(self, '_insp_sel', None),
                                'h': int(getattr(self, '_insp_h', 260))},
                'theme_accent':  ACCENT,
                'theme_bg':      BG,
                'always_on_top': self.always_on_top_var.get(),
                'confirm_quit':  self.confirm_quit_var.get(),
                'lpd8_led_on':   (self.lpd8_led_var.get() if hasattr(self, 'lpd8_led_var') else False),
                'hostapi':       self.hostapi_var.get(),
                'amp_input':     self.amp_in_var.get(),
                'amp_output':    self.amp_out_var.get(),
                'tuner_input':   self.t_dev_var.get(),
                'tankg_port':    (self._tg_port_device() if hasattr(self, 'tg_port_box') else getattr(self, '_tg_saved_port', None)),
            }
            with open(SESSION_FILE, 'w') as f:
                json.dump(s, f, indent=2)
        except Exception:
            pass

    # ── close ────────────────────────────────────────────────


    # ── TAB: Pedals ──────────────────────────────────────────

    # ── Pedals tab: the board (chain + inactive tray) on top, an IDE-style inspector docked below ──

    _mini_imgs = {}
    _fonts = {}

    @classmethod
    def _text_width(cls, font, text):
        f = cls._fonts.get(font)
        if f is None:
            f = cls._fonts[font] = tkfont.Font(font=font)
        return f.measure(text)

    def _mini_btn(self, parent, text, command, width_px=None, **kw):
        """A small rounded button (a Label with button behaviour), compact enough for the inspector and the top bar."""
        font = (FF, 9)
        try:
            bgc = parent.cget('bg')
        except tk.TclError:
            bgc = BG
        try:
            w = width_px or (self._text_width(font, text) + 22)
        except tk.TclError:
            w = width_px or 70
        h = 22
        b = tk.Label(parent, text=text, bg=bgc, fg=FG, font=font, bd=0, padx=0, pady=0, cursor='hand2',
                     compound='center', disabledforeground='#5a6068', **kw)
        if HAS_PIL:
            def img(fill, outline):
                key = (w, h, bgc, fill, outline)
                ph = App._mini_imgs.get(key)
                if ph is None:
                    ph = ImageTk.PhotoImage(_button_asset_image((w, h), 7, fill, outline, bgc, 1))
                    App._mini_imgs[key] = ph
                    _UI_IMAGE_REFS.append(ph)
                return ph
            normal, hover = img('#242b32', '#38434d'), img('#2e3740', '#4a5a66')
            b.configure(image=normal, width=w, height=h)
        else:
            normal = hover = None
            b.configure(bg='#262626', padx=6, pady=1, highlightthickness=1, highlightbackground='#3a3a3a')

        def _click(_e):
            if str(b.cget('state')) != 'disabled':
                command()
        b.bind('<Button-1>', _click)
        b.bind('<Enter>', lambda e: (b.configure(image=hover) if hover is not None else b.configure(bg='#333333'))
               if str(b.cget('state')) != 'disabled' else None)
        b.bind('<Leave>', lambda e: (b.configure(image=normal) if normal is not None else b.configure(bg='#262626')))
        return b

    def _bind_wheel(self, canvas):
        """Mouse-wheel scrolling for a scrollable canvas: one app-wide handler finds the scroll area under the pointer."""
        if not hasattr(self, '_wheel_canvases'):
            self._wheel_canvases = []
        self._wheel_canvases.append(canvas)
        if getattr(self, '_wheel_bound', False):
            return
        self._wheel_bound = True

        def _wheel(e):
            w = e.widget
            while w is not None and not isinstance(w, str):
                if w in self._wheel_canvases:
                    try:
                        if w.winfo_exists() and w.bbox('all') and w.bbox('all')[3] > w.winfo_height():
                            w.yview_scroll(int(-e.delta / 120) or (-1 if e.delta > 0 else 1), 'units')
                    except tk.TclError:
                        pass
                    return
                w = getattr(w, 'master', None)
        self.bind_all('<MouseWheel>', _wheel, add='+')

    def _pedal_page(self, code, static=False):
        """One page in the inspector: for a pedal, a header row (on/off, presets, position); either way a flow of control
        cards. The static pages (input, amp, output) have no header."""
        page = tk.Frame(self._insp_body, bg=BG)
        if not static:
            page.head = tk.Frame(page, bg=BG)
            page.head.pack(fill='x', padx=8, pady=(6, 2))
        page.flow = _FlowFrame(page, BG)
        page.flow.pack(fill='x', padx=8, pady=(6 if static else 2, 6))
        (self._static_pages if static else self._pedal_pages)[code] = page
        return page

    def _pcard(self, page, title):
        """A titled group of controls inside a pedal's page."""
        card = self._card(page.flow, title, nested=False, pad=(8, 6))
        page.flow.add(card.outer)
        return card

    def _tab_pedals(self, root):
        self._pedal_widgets = {}   # attr name -> {'kind': 'slider'|'radio', 'widget', 'val_var', 'fmt'}, for _pedal_widget_sync()
        self._fx_rows = {}         # name -> {pos_var, up, down, side}, for the position row
        self._pedal_pages = {}     # code -> that pedal's page in the inspector
        self._static_pages = {}    # 'input' / 'amp' / 'output' -> their pages: built once, never rebuilt
        self._wheel_canvases = []
        # code -> on/off BooleanVar. _update_pedal_led() reads the var rather than amp.pedals.<code>_on, because a
        # MIDI toggle sets the var *before* it updates the attribute (see _midi_toggle_action).
        self._pedal_on_vars = {}
        if not hasattr(self, '_insp_open'):
            self._insp_open, self._insp_sel, self._insp_h, self._insp_max = ['amp'], 'amp', 260, False

        # ── containers: a vertical splitter, board above, inspector below (only present while a pedal is open) ──
        paned = tk.PanedWindow(root, orient='vertical', sashwidth=7, sashrelief='flat', bd=0, bg=BG, opaqueresize=True)
        paned.pack(fill='both', expand=True)
        self._pedals_paned = paned
        board_host = tk.Frame(paned, bg=BG)
        board_inner = self._scrollable(board_host, autohide=True)
        self._bind_wheel(board_inner.master)
        self._pedals_canvas = board_inner.master
        self._board_inner = board_inner
        self._board_host = board_host
        paned.add(board_host, stretch='always', minsize=120)
        insp = tk.Frame(paned, bg=PANEL)
        self._insp = insp
        tk.Frame(insp, bg=ACCENT, height=2).pack(fill='x')
        hdr = tk.Frame(insp, bg='#171717')
        hdr.pack(fill='x')
        title = tk.Frame(hdr, bg='#171717')
        title.pack(side='left', padx=(10, 0), pady=3)
        self._insp_swatch = tk.Canvas(title, width=10, height=10, bg='#171717', highlightthickness=0)
        self._insp_swatch.pack(side='left', padx=(0, 6))
        self._insp_title = tk.Label(title, text='', bg='#171717', fg=FG, font=(FF, 10, 'bold'))
        self._insp_title.pack(side='left')
        tk.Label(title, text='   click another pedal on the board to switch  ·  click this one again to close',
                 bg='#171717', fg=DIM, font=(FF, 8)).pack(side='left')
        acts = tk.Frame(hdr, bg='#171717')
        acts.pack(side='right', padx=4, pady=3)
        self._insp_max_btn = self._mini_btn(acts, 'Maximize', self._insp_toggle_max, width_px=72)
        self._insp_max_btn.pack(side='left', padx=2)
        self._mini_btn(acts, '✕', self._insp_close_all).pack(side='left', padx=2)
        body = tk.Frame(insp, bg=BG)
        body.pack(fill='both', expand=True)
        self._insp_body = self._scrollable(body, autohide=True)
        self._bind_wheel(self._insp_body.master)
        paned.bind('<Configure>', lambda e: self._insp_fit_later())

        # the Input, Amp and Output pages hold the audio settings: built once here, while the pedal pages and the board
        # below are rebuilt whenever a profile is loaded
        for code in ('input', 'amp', 'eq', 'output'):
            self._pedal_page(code, static=True)
        self._build_io_pages(self._static_pages['input'], self._static_pages['output'])
        self._build_amp_page(self._static_pages['amp'])
        self._build_pedal_content()

    def _build_pedal_content(self):
        """The pedal pages and the board. Read from the pedals' live values, so calling this again after a profile load
        brings every control in line."""
        self._pedal_widgets = {}
        self._fx_rows = {}
        self._pedal_pages = {}
        self._pedal_on_vars = {}
        p = self.amp.pedals
        board_inner = self._board_inner

        def on_off(head, attr, label_text):
            """(frame, on_var) for a pedal's Enabled checkbox. The default is the pedal's live state, so rebuilding
            the tab after a profile load shows the real state."""
            h = tk.Frame(head, bg=BG)
            h.pack(side='left', padx=(0, 12))
            v = tk.BooleanVar(value=bool(getattr(self.amp.pedals, attr)))

            def _tog():
                setattr(self.amp.pedals, attr, v.get())
            ttk.Checkbutton(h, text=label_text, variable=v, command=_tog).pack(side='left')
            # Tracing the variable itself catches every way it can change (a MIDI pad, a keybind, the board's LED)
            if attr.endswith('_on'):
                code = attr[:-3]
                self._pedal_on_vars[code] = v
                v.trace_add('write', lambda *_a, code=code: self._update_pedal_led(code))
            return h, v

        def _sl(parent, label, lo, hi, default, cb, fmt=None, length=70, attr=None):
            row = tk.Frame(parent, bg=PANEL)
            row.pack(fill='x', padx=8, pady=1)
            tk.Label(row, text=label, bg=PANEL, fg=FG, font=(FF, 9), width=15, anchor='w').pack(side='left')
            vv = tk.StringVar(value=(fmt(default) if fmt else f'{default:.2f}'))

            def _cmd(v):
                fv = float(v)
                vv.set(fmt(fv) if fmt else f'{fv:.2f}')
                cb(fv)
            sl = self._scale(row, lo, hi, _cmd, default, length=length)
            sl.pack(side='left', padx=4, fill='x', expand=True)
            tk.Label(row, textvariable=vv, bg=PANEL, fg=DIM, font=(FF, 9), width=7, anchor='w').pack(side='left')
            if attr:
                self._pedal_widgets[attr] = dict(kind='slider', widget=sl, val_var=vv, fmt=fmt, lo=lo, hi=hi, label=label)
            return sl

        def _radio_row(parent, label, options, attr, default):
            row = tk.Frame(parent, bg=PANEL)
            row.pack(fill='x', padx=8, pady=1)
            if label:
                tk.Label(row, text=label, bg=PANEL, fg=FG, font=(FF, 9), width=7, anchor='w').pack(side='left')
            v = tk.StringVar(value=default)
            for val, txt in options:
                tk.Radiobutton(row, text=txt, variable=v, value=val, bg=PANEL, fg=FG, selectcolor='#2a3540',
                               activebackground=PANEL, font=(FF, 9), pady=0,
                               command=lambda a=attr, vv=v: setattr(self.amp.pedals, a, vv.get())
                               ).pack(side='left', padx=3)
            self._pedal_widgets[attr] = dict(kind='radio', widget=v, options=[(o, t) for o, t in options])
            return v

        def _note(parent, text):
            tk.Label(parent, text=text, bg=PANEL, fg=DIM, font=(FF, 8), wraplength=250, justify='left', anchor='w'
                     ).pack(anchor='w', padx=8, pady=(1, 4))

        def _head(page, code, label):
            """The page header: Enabled, preset buttons, and the position buttons on the right."""
            _, var = on_off(page.head, code + '_on', label)
            self._build_pedal_preset_row(page.head, code)
            self._fx_reorder_row(page.head, code)
            return var

        # ── Compressor ───────────────────────────────────────
        pg = self._pedal_page('comp')
        self.comp_var = _head(pg, 'comp', 'Enabled')
        c = self._pcard(pg, 'Dynamics')
        _sl(c, 'Threshold (dB)', -40.0, 0.0, p.comp_thresh, lambda v: setattr(self.amp.pedals, 'comp_thresh', v),
            fmt=lambda v: f'{v:.0f} dB', attr='comp_thresh')
        _sl(c, 'Ratio', 1.0, 20.0, p.comp_ratio, lambda v: setattr(self.amp.pedals, 'comp_ratio', v),
            fmt=lambda v: f'{v:.1f}:1', attr='comp_ratio')
        c = self._pcard(pg, 'Timing')
        _sl(c, 'Attack (ms)', 0.5, 50.0, p.comp_attack, lambda v: setattr(self.amp.pedals, 'comp_attack', v),
            fmt=lambda v: f'{v:.1f} ms', attr='comp_attack')
        _sl(c, 'Release (ms)', 20.0, 500.0, p.comp_release, lambda v: setattr(self.amp.pedals, 'comp_release', v),
            fmt=lambda v: f'{v:.0f} ms', attr='comp_release')
        c = self._pcard(pg, 'Output')
        _sl(c, 'Makeup gain (dB)', 0.0, 24.0, p.comp_makeup, lambda v: setattr(self.amp.pedals, 'comp_makeup', v),
            fmt=lambda v: f'{v:+.1f} dB', attr='comp_makeup')
        _sl(c, 'Warmth', 0.0, 1.0, p.comp_warmth, lambda v: setattr(self.amp.pedals, 'comp_warmth', v),
            fmt=lambda v: f'{int(v*100)}%', attr='comp_warmth')

        # ── Wah ──────────────────────────────────────────────
        pg = self._pedal_page('wah')
        self.wah_var = _head(pg, 'wah', 'Enabled')
        mode_card = self._pcard(pg, 'Mode')
        mode_row = tk.Frame(mode_card, bg=PANEL)
        mode_row.pack(fill='x', padx=8, pady=1)
        self.wah_mode_var = tk.StringVar(value=p.wah_mode)
        self._pedal_widgets['wah_mode'] = dict(kind='radio', widget=self.wah_mode_var)

        def _tog_wah_mode():
            self.amp.pedals.wah_mode = self.wah_mode_var.get()
            self._wah_refresh_ui()
        for val, txt in [('manual', 'Manual'), ('auto', 'Auto sweep'), ('envelope', 'Envelope')]:
            tk.Radiobutton(mode_row, text=txt, variable=self.wah_mode_var, value=val, bg=PANEL, fg=FG,
                           selectcolor='#2a3540', activebackground=PANEL, font=(FF, 9), pady=0,
                           command=_tog_wah_mode).pack(side='left', padx=3)
        # manual: position (also driven by the Left/Right arrow keybinds on the Settings tab)
        self.wah_manual_frame = tk.Frame(mode_card, bg=PANEL)
        self.wah_manual_frame.pack(fill='x')
        _sl(self.wah_manual_frame, 'Position', 0.0, 1.0, p.wah_pos, lambda v: setattr(self.amp.pedals, 'wah_pos', v),
            fmt=lambda v: f'{int(v*100)}%', attr='wah_pos')
        _note(self.wah_manual_frame, '◄ ► keys move it (see the Settings tab).')
        # auto sweep
        self.wah_auto_frame = tk.Frame(mode_card, bg=PANEL)
        _sl(self.wah_auto_frame, 'Sweep rate (Hz)', 0.05, 8.0, p.wah_auto_rate,
            lambda v: setattr(self.amp.pedals, 'wah_auto_rate', v), fmt=lambda v: f'{v:.2f} Hz', attr='wah_auto_rate')
        _sl(self.wah_auto_frame, 'Sweep intensity', 0.0, 1.0, p.wah_auto_depth,
            lambda v: setattr(self.amp.pedals, 'wah_auto_depth', v), fmt=lambda v: f'{int(v*100)}%', attr='wah_auto_depth')
        # envelope: the filter follows how hard you pick
        self.wah_env_frame = tk.Frame(mode_card, bg=PANEL)
        _sl(self.wah_env_frame, 'Sensitivity', 0.0, 1.0, p.wah_env_sens,
            lambda v: setattr(self.amp.pedals, 'wah_env_sens', v), fmt=lambda v: f'{int(v*100)}%', attr='wah_env_sens')
        _sl(self.wah_env_frame, 'Decay', 0.0, 1.0, p.wah_env_decay,
            lambda v: setattr(self.amp.pedals, 'wah_env_decay', v), fmt=lambda v: f'{int(v*100)}%', attr='wah_env_decay')
        _radio_row(self.wah_env_frame, 'Filter', [('wah', 'Wah'), ('bandpass', 'Band'), ('lowpass', 'LP'), ('highpass', 'HP')],
                   'wah_env_type', p.wah_env_type)
        _radio_row(self.wah_env_frame, 'Sweep', [('up', 'Up'), ('down', 'Down')], 'wah_env_dir', p.wah_env_dir)
        c = self._pcard(pg, 'Range and Q')
        _sl(c, 'Low (Hz)', 100, 2500, p.wah_range_lo, lambda v: setattr(self.amp.pedals, 'wah_range_lo', v),
            fmt=lambda v: f'{int(v)} Hz')
        _sl(c, 'High (Hz)', 500, 3500, p.wah_range_hi, lambda v: setattr(self.amp.pedals, 'wah_range_hi', v),
            fmt=lambda v: f'{int(v)} Hz')
        _sl(c, 'Resonance (Q)', 1.0, 8.0, p.wah_q, lambda v: setattr(self.amp.pedals, 'wah_q', v),
            fmt=lambda v: f'{v:.1f}', attr='wah_q')
        _note(c, 'Defaults are guitar-voiced; bass players usually want a lower sweep, e.g. 150-800 Hz.')
        self._wah_refresh_ui()

        # ── Fuzz ─────────────────────────────────────────────
        pg = self._pedal_page('fuzz')
        self.fuzz_var = _head(pg, 'fuzz', 'Enabled')
        c = self._pcard(pg, 'Type')
        _radio_row(c, '', [('fuzz_face', 'Fuzz Face'), ('tone_bender', 'Tone Bender'), ('big_muff', 'Big Muff')],
                   'fuzz_mode', p.fuzz_mode)
        muff_row = tk.Frame(c, bg=PANEL)
        muff_row.pack(fill='x', padx=8, pady=1)
        tk.Label(muff_row, text='Muff tone', bg=PANEL, fg=FG, font=(FF, 9), width=9, anchor='w').pack(side='left')
        self.muff_tone_var = tk.StringVar(value=p.muff_tone)
        for val, txt in [('full', 'Full'), ('flat', 'Flat'), ('scoop', 'Scoop')]:
            tk.Radiobutton(muff_row, text=txt, variable=self.muff_tone_var, value=val, bg=PANEL, fg=FG,
                           selectcolor='#2a3540', activebackground=PANEL, font=(FF, 9), pady=0,
                           command=lambda: setattr(self.amp.pedals, 'muff_tone', self.muff_tone_var.get())
                           ).pack(side='left', padx=3)
        c = self._pcard(pg, 'Level')
        _sl(c, 'Drive', 1.0, 10.0, p.fuzz_drive, lambda v: setattr(self.amp.pedals, 'fuzz_drive', v), attr='fuzz_drive')
        _sl(c, 'Volume', 0.1, 1.0, p.fuzz_vol, lambda v: setattr(self.amp.pedals, 'fuzz_vol', v),
            fmt=lambda v: f'{int(v*100)}%', attr='fuzz_vol')

        # ── Distortion ───────────────────────────────────────
        pg = self._pedal_page('dist')
        self.dist_var = _head(pg, 'dist', 'Enabled')
        c = self._pcard(pg, 'Type')
        _radio_row(c, '', [('ds1', 'DS-1'), ('rat', 'RAT'), ('dist_plus', 'Dist+'), ('metal', 'Metal')],
                   'dist_mode', p.dist_mode)
        c = self._pcard(pg, 'Level')
        _sl(c, 'Drive', 1.0, 10.0, p.dist_drive, lambda v: setattr(self.amp.pedals, 'dist_drive', v), attr='dist_drive')
        _sl(c, 'Tone', 0.0, 1.0, p.dist_tone, lambda v: setattr(self.amp.pedals, 'dist_tone', v),
            fmt=lambda v: f'{int(v*100)}%', attr='dist_tone')
        _sl(c, 'Volume', 0.1, 1.0, p.dist_vol, lambda v: setattr(self.amp.pedals, 'dist_vol', v),
            fmt=lambda v: f'{int(v*100)}%', attr='dist_vol')

        # ── Overdrive / Boost ────────────────────────────────
        pg = self._pedal_page('od')
        self.od_var = _head(pg, 'od', 'Enabled')
        c = self._pcard(pg, 'Type')
        _radio_row(c, '', [('tubescreamer', 'Tubescreamer'), ('klon', 'Klon'), ('bd2', 'Blues Driver'), ('boost', 'Boost')],
                   'od_mode', p.od_mode)
        c = self._pcard(pg, 'Level')
        _sl(c, 'Drive', 1.0, 10.0, p.od_drive, lambda v: setattr(self.amp.pedals, 'od_drive', v), attr='od_drive')
        _sl(c, 'Volume', 0.1, 1.0, p.od_vol, lambda v: setattr(self.amp.pedals, 'od_vol', v),
            fmt=lambda v: f'{int(v*100)}%', attr='od_vol')

        # ── Phaser ───────────────────────────────────────────
        pg = self._pedal_page('pitch')
        self.pitch_var = _head(pg, 'pitch', 'Enabled')
        c = self._pcard(pg, 'Voice 1')
        _sl(c, 'Interval (semitones)', -12, 12, p.pitch_semi,
            lambda v: setattr(self.amp.pedals, 'pitch_semi', int(round(v))),
            fmt=lambda v: f'{int(round(v)):+d}', attr='pitch_semi')
        _sl(c, 'Fine tune (cents)', -50, 50, p.pitch_cents,
            lambda v: setattr(self.amp.pedals, 'pitch_cents', int(round(v))),
            fmt=lambda v: f'{int(round(v)):+d}', attr='pitch_cents')
        c = self._pcard(pg, 'Voice 2')
        _sl(c, 'Interval (semitones)', -12, 12, p.pitch_semi2,
            lambda v: setattr(self.amp.pedals, 'pitch_semi2', int(round(v))),
            fmt=lambda v: f'{int(round(v)):+d}', attr='pitch_semi2')
        _sl(c, 'Level', 0.0, 1.0, p.pitch_level2, lambda v: setattr(self.amp.pedals, 'pitch_level2', v),
            fmt=lambda v: 'off' if v <= 0.005 else f'{int(v*100)}%', attr='pitch_level2')
        c = self._pcard(pg, 'Blend')
        _sl(c, 'Mix (dry to shifted)', 0.0, 1.0, p.pitch_mix, lambda v: setattr(self.amp.pedals, 'pitch_mix', v),
            fmt=lambda v: f'{int(v*100)}%', attr='pitch_mix')
        _note(c, 'Octave up is +12, octave down -12, a fifth +7. For a detuner set the interval to 0 and use a few cents at 50% mix. Works best on single notes and open chords.')

        pg = self._pedal_page('phaser')
        self.phaser_var = _head(pg, 'phaser', 'Enabled')
        c = self._pcard(pg, 'Sweep')
        _sl(c, 'Rate (Hz)', 0.05, 5.0, p.phaser_rate, lambda v: setattr(self.amp.pedals, 'phaser_rate', v),
            fmt=lambda v: f'{v:.2f} Hz', attr='phaser_rate')
        _sl(c, 'Depth', 0.0, 1.0, p.phaser_depth, lambda v: setattr(self.amp.pedals, 'phaser_depth', v),
            fmt=lambda v: f'{int(v*100)}%', attr='phaser_depth')
        _sl(c, 'Feedback', 0.0, 0.9, p.phaser_feedback, lambda v: setattr(self.amp.pedals, 'phaser_feedback', v),
            fmt=lambda v: f'{int(v*100)}%', attr='phaser_feedback')
        _note(c, 'Four-stage phaser, 50/50 with the dry signal. Feedback sharpens the notches.')

        # ── Chorus / Flanger / Vibrato / Doubler ─────────────
        pg = self._pedal_page('chorus')
        self.ch_var = _head(pg, 'chorus', 'Enabled')
        c = self._pcard(pg, 'Type')
        _radio_row(c, '', [('chorus', 'Chorus'), ('flanger', 'Flanger'), ('vibrato', 'Vibrato'), ('doubler', 'Doubler')],
                   'chorus_mode', p.chorus_mode)
        c = self._pcard(pg, 'Sound')
        _sl(c, 'Rate (Hz)', 0.1, 5.0, p.chorus_rate, lambda v: setattr(self.amp.pedals, 'chorus_rate', v),
            fmt=lambda v: f'{v:.2f} Hz', attr='chorus_rate')
        _sl(c, 'Depth', 0.0, 1.0, p.chorus_depth, lambda v: setattr(self.amp.pedals, 'chorus_depth', v),
            fmt=lambda v: f'{int(v*100)}%', attr='chorus_depth')
        _sl(c, 'Mix', 0.0, 1.0, p.chorus_mix, lambda v: setattr(self.amp.pedals, 'chorus_mix', v),
            fmt=lambda v: f'{int(v*100)}%', attr='chorus_mix')
        _note(c, 'Vibrato is always fully wet (Mix has no effect). Doubler: Depth sets the delay (10-25 ms), Rate the slow drift.')

        # ── Tremolo ──────────────────────────────────────────
        pg = self._pedal_page('tremolo')
        self.trem_var = _head(pg, 'tremolo', 'Enabled')
        c = self._pcard(pg, 'Tremolo')
        _sl(c, 'Rate (Hz)', 0.5, 15.0, p.tremolo_rate, lambda v: setattr(self.amp.pedals, 'tremolo_rate', v),
            fmt=lambda v: f'{v:.1f} Hz', attr='tremolo_rate')
        _sl(c, 'Depth', 0.0, 1.0, p.tremolo_depth, lambda v: setattr(self.amp.pedals, 'tremolo_depth', v),
            fmt=lambda v: f'{int(v*100)}%', attr='tremolo_depth')
        _sl(c, 'Shape', 0.0, 1.0, p.tremolo_shape, lambda v: setattr(self.amp.pedals, 'tremolo_shape', v),
            fmt=lambda v: f'{int(v*100)}%', attr='tremolo_shape')
        _note(c, 'Shape: smooth to choppy.')

        # ── Rotary speaker ───────────────────────────────────
        pg = self._pedal_page('rotary')
        self.rot_var = _head(pg, 'rotary', 'Enabled')
        c = self._pcard(pg, 'Speed')
        _radio_row(c, '', [('slow', 'Slow'), ('fast', 'Fast'), ('brake', 'Brake')], 'rotary_speed', p.rotary_speed)
        _sl(c, 'Slow rate (Hz)', 0.2, 2.0, p.rotary_slow, lambda v: setattr(self.amp.pedals, 'rotary_slow', v),
            fmt=lambda v: f'{v:.2f} Hz', attr='rotary_slow')
        _sl(c, 'Fast rate (Hz)', 3.0, 10.0, p.rotary_fast, lambda v: setattr(self.amp.pedals, 'rotary_fast', v),
            fmt=lambda v: f'{v:.1f} Hz', attr='rotary_fast')
        c = self._pcard(pg, 'Sound')
        _sl(c, 'Depth', 0.0, 1.0, p.rotary_depth, lambda v: setattr(self.amp.pedals, 'rotary_depth', v),
            fmt=lambda v: f'{int(v*100)}%', attr='rotary_depth')
        _sl(c, 'Speed-up / down', 0.0, 1.0, p.rotary_ramp, lambda v: setattr(self.amp.pedals, 'rotary_ramp', v),
            fmt=lambda v: f'{int(v*100)}%', attr='rotary_ramp')
        _sl(c, 'Level (dry-wet)', 0.0, 1.0, p.rotary_mix, lambda v: setattr(self.amp.pedals, 'rotary_mix', v),
            fmt=lambda v: f'{int(v*100)}%', attr='rotary_mix')
        _note(c, "Like the Keeley Dark Side's rotary: pick Slow or Fast and the horn and drum coast to the new speed. Brake stops them.")

        # ── Delay ────────────────────────────────────────────
        pg = self._pedal_page('delay')
        self.dly_var = _head(pg, 'delay', 'Enabled')
        c = self._pcard(pg, 'Time')
        _radio_row(c, 'Mode', [('tape', 'Tape'), ('digital', 'Digital')], 'delay_mode', p.delay_mode)
        link_row = tk.Frame(c, bg=PANEL)
        link_row.pack(fill='x', padx=8, pady=1)
        self.dly_link_var = tk.BooleanVar(value=p.delay_bpm_link)

        def _tog_link():
            self.amp.pedals.delay_bpm_link = self.dly_link_var.get()
            self._dly_refresh_ui()
        ttk.Checkbutton(link_row, text='Sync to metronome BPM', variable=self.dly_link_var, command=_tog_link
                        ).pack(side='left')
        self.dly_note_frame = tk.Frame(c, bg=PANEL)
        self.dly_note_frame.pack(fill='x', padx=8, pady=1)
        self.dly_note_var = tk.StringVar(value=p.delay_note)
        for val, txt in [('dotted8', 'Dotted 8th'), ('quarter', 'Quarter'), ('half', 'Half')]:
            tk.Radiobutton(self.dly_note_frame, text=txt, variable=self.dly_note_var, value=val, bg=PANEL, fg=FG,
                           selectcolor='#2a3540', activebackground=PANEL, font=(FF, 9), pady=0,
                           command=lambda: setattr(self.amp.pedals, 'delay_note', self.dly_note_var.get())
                           ).pack(side='left', padx=3)
        self.dly_note_ms = tk.Label(self.dly_note_frame, text='', bg=PANEL, fg=DIM, font=(FF, 8))
        self.dly_note_ms.pack(side='left', padx=4)
        self.dly_time_frame = tk.Frame(c, bg=PANEL)
        self.dly_time_frame.pack(fill='x', padx=8, pady=1)
        tk.Label(self.dly_time_frame, text='Time (ms)', bg=PANEL, fg=FG, font=(FF, 9), width=15, anchor='w').pack(side='left')
        self.dly_time_var = tk.StringVar(value=f'{int(p.delay_time*1000)} ms')

        def _dly_time_cb(v):
            self.amp.pedals.delay_time = float(v) / 1000.0
            self.dly_time_var.set(f'{int(float(v))} ms')
        self.dly_time_sl = self._scale(self.dly_time_frame, 10, 2000, _dly_time_cb, p.delay_time * 1000, length=70)
        self.dly_time_sl.pack(side='left', padx=4, fill='x', expand=True)
        tk.Label(self.dly_time_frame, textvariable=self.dly_time_var, bg=PANEL, fg=DIM, font=(FF, 9), width=7,
                 anchor='w').pack(side='left')
        c = self._pcard(pg, 'Repeats')
        _sl(c, 'Feedback', 0.0, 0.95, p.delay_feedback, lambda v: setattr(self.amp.pedals, 'delay_feedback', v),
            fmt=lambda v: f'{int(v*100)}%', attr='delay_feedback')
        _sl(c, 'Mix', 0.0, 1.0, p.delay_mix, lambda v: setattr(self.amp.pedals, 'delay_mix', v),
            fmt=lambda v: f'{int(v*100)}%', attr='delay_mix')
        self._dly_refresh_ui()

        # ── Reverb ───────────────────────────────────────────
        pg = self._pedal_page('reverb')
        self._rev_page = pg
        self.rev_var = _head(pg, 'reverb', 'Enabled')
        c = self._pcard(pg, 'Type')
        self.rev_type_var = _radio_row(c, '', [('room', 'Room'), ('plate', 'Plate'), ('spring', 'Spring'), ('cloud', 'Cloud'),
                                                  ('shimmer', 'Shimmer')],
                                       'reverb_type', p.reverb_type)
        _sl(c, 'Size', 0.1, 1.0, p.reverb_size, lambda v: setattr(self.amp.pedals, 'reverb_size', v),
            fmt=lambda v: f'{int(v*100)}%', attr='reverb_size')
        _sl(c, 'Mix', 0.0, 1.0, p.reverb_mix, lambda v: setattr(self.amp.pedals, 'reverb_mix', v),
            fmt=lambda v: f'{int(v*100)}%', attr='reverb_mix')
        # Decay and Damping only mean something for Plate / Spring / Cloud (the Room reverb has a fixed decay)
        self.rev_extra_frame = self._pcard(pg, 'Tail')
        _sl(self.rev_extra_frame, 'Decay', 0.0, 1.0, p.reverb_decay, lambda v: setattr(self.amp.pedals, 'reverb_decay', v),
            fmt=lambda v: f'{int(v*100)}%', attr='reverb_decay')
        _sl(self.rev_extra_frame, 'Damping', 0.0, 1.0, p.reverb_damp, lambda v: setattr(self.amp.pedals, 'reverb_damp', v),
            fmt=lambda v: f'{int(v*100)}%', attr='reverb_damp')
        self.rev_shimmer_card = self._pcard(pg, 'Shimmer')
        _sl(self.rev_shimmer_card, 'Shimmer amount', 0.0, 1.0, p.reverb_shimmer,
            lambda v: setattr(self.amp.pedals, 'reverb_shimmer', v),
            fmt=lambda v: f'{int(v*100)}%', attr='reverb_shimmer')
        _note(self.rev_shimmer_card, 'How much of the tail is fed back an octave higher: more is a bigger, higher, choir-like wash.')
        self.rev_type_var.trace_add('write', lambda *_a: self._rev_refresh_ui())
        self._rev_refresh_ui()

        # Poll the BPM-link ms display; guarded so rebuilding the tab (after a profile load) doesn't stack loops.
        if not getattr(self, '_dly_bpm_poll_started', False):
            self._dly_bpm_poll_started = True
            self._poll_dly_bpm()

        # ── the board: mute, reset, chain, tray ──────────────
        self._build_pedal_board(board_inner)
        if not HAS_PIL and not self._insp_open:      # no board to click on: open every pedal as a tab
            self._insp_open = list(self._pedal_pages)
            self._insp_sel = self._insp_open[0]
        self._insp_open = [c for c in self._insp_open if c in self._pedal_pages or c in self._static_pages]
        if self._insp_sel not in self._insp_open:
            self._insp_sel = self._insp_open[-1] if self._insp_open else None
        self._relayout_pedals()
        self._insp_sync(first=True)

    def _rebuild_pedals_ui(self):
        _trail('rebuild pedals UI')
        """Tear down and rebuild the whole Pedals tab. _tab_pedals() reads every control's default from the pedal's
        current live value, so this is the simplest way to bring ~35 pedal controls in sync after a profile load
        sets them all programmatically. Which pedals are open in the inspector is kept."""
        for page in list(self._pedal_pages.values()):
            page.destroy()
        for child in self._board_inner.winfo_children():
            child.destroy()
        self._build_pedal_content()
        # The rebuilt tab makes fresh on/off variables whose initial values never fire the write-trace that
        # normally refreshes the LPD8, so push the new state to the pads explicitly.
        self._lpd8_refresh_leds(force=True)

    # ── the inspector panel ──────────────────────────────────

    def _open_pedal(self, code):
        """Show a pedal's controls in the inspector (the board's tiles are its tabs), opening the panel if needed."""
        _trail(f'open inspector page {code}')
        if code not in self._pedal_pages and code not in self._static_pages:
            return
        self._insp_open = [code]
        self._insp_sel = code
        self._insp_sync()

    def _insp_close_tab(self, code):
        if code in self._insp_open:
            self._insp_open.remove(code)
        if self._insp_sel == code:
            self._insp_sel = self._insp_open[-1] if self._insp_open else None
        self._insp_sync()

    def _insp_close_all(self):
        self._insp_open, self._insp_sel, self._insp_max = [], None, False
        self._insp_sync()

    def _insp_toggle_max(self):
        self._insp_max = not self._insp_max
        self._insp_sync()

    _INSP_MIN_H = 150

    def _insp_fit_later(self):
        """Re-fit the split once the current round of layout has settled (cheap to call repeatedly)."""
        if getattr(self, '_insp_fit_pending', False):
            return
        self._insp_fit_pending = True

        def _run():
            self._insp_fit_pending = False
            self._insp_place_sash()
        self.after_idle(_run)

    def _insp_place_sash(self):
        """Put the split right below the pedals, so the board takes only the height its tiles need and the inspector
        gets everything else (and so rarely needs to scroll). If the window is too short for both, the inspector
        keeps a minimum height and the board scrolls."""
        paned = getattr(self, '_pedals_paned', None)
        try:
            if paned is None or len(paned.panes()) != 2:
                return
            paned.update_idletasks()
            total = paned.winfo_height()
            if total <= 1:
                return
            need = self._board_inner.winfo_reqheight() + 6
            y = max(100, min(need, total - self._INSP_MIN_H))
            if abs(paned.sash_coord(0)[1] - y) > 1:
                paned.sash_place(0, 0, y)
        except tk.TclError:
            pass

    def _insp_sync(self, first=False):
        """Bring the inspector in line with self._insp_open / _insp_sel / _insp_max: show or hide the panel, redraw
        its tab strip, and show the selected pedal's page."""
        paned, insp, board = self._pedals_paned, self._insp, self._board_host
        panes = [str(x) for x in paned.panes()]
        if not self._insp_open:
            if str(insp) in panes:
                paned.forget(insp)
            if str(board) not in [str(x) for x in paned.panes()]:
                paned.add(board, stretch='always', minsize=120)
            self._refresh_board_selection()
            return
        if self._insp_max:
            if str(board) in panes:
                paned.forget(board)
        elif str(board) not in panes:
            paned.add(board, before=insp, stretch='always', minsize=120) if str(insp) in panes \
                else paned.add(board, stretch='always', minsize=120)
        if str(insp) not in [str(x) for x in paned.panes()]:
            paned.add(insp, stretch='never', minsize=self._INSP_MIN_H)
            self.after_idle(self._insp_place_sash)
        elif not self._insp_max and len(paned.panes()) == 2 and (first or str(board) not in panes):
            self.after_idle(self._insp_place_sash)
        try:                                    # maximized, the panel is the only pane and must take all the height
            paned.paneconfigure(insp, stretch='always' if self._insp_max else 'never')
        except tk.TclError:
            pass
        self._insp_max_btn.configure(text=('Restore' if self._insp_max else 'Maximize'))
        # the title: which pedal this is (the board's tiles are the tabs)
        if self._insp_sel in PEDAL_ICON_SPECS:
            self._insp_swatch.delete('all')
            self._insp_swatch.create_rectangle(0, 0, 9, 9, fill=PEDAL_ICON_SPECS[self._insp_sel][1], outline='')
            self._insp_title.configure(text=PEDAL_SECTION_TITLES.get(self._insp_sel, self._insp_sel))
        elif self._insp_sel in RIG_TILES:
            self._insp_swatch.delete('all')
            self._insp_swatch.create_rectangle(0, 0, 9, 9, fill=(ACCENT if self._insp_sel == AMP_MARKER else self._WIRE), outline='')
            self._insp_title.configure(text=RIG_TILES[self._insp_sel][0] + '  ·  ' + RIG_TILES[self._insp_sel][1])
        # the page
        for page in list(self._pedal_pages.values()) + list(self._static_pages.values()):
            page.pack_forget()
        sel = self._pedal_pages.get(self._insp_sel) or self._static_pages.get(self._insp_sel)
        if sel is not None:
            sel.pack(fill='x')
            self._insp_body.update_idletasks()
            self._insp_body.master.configure(scrollregion=self._insp_body.master.bbox('all'))
            if getattr(self, '_insp_shown', None) != self._insp_sel:
                self._insp_body.master.yview_moveto(0)
            self._insp_shown = self._insp_sel
        self._refresh_board_selection()

    # ── order, position, on/off ──────────────────────────────

    def _build_pedal_preset_row(self, parent, code):
        """Save / Load for one pedal's own settings, packed on the left of the page header."""
        row = tk.Frame(parent, bg=BG)
        row.pack(side='left')
        self._mini_btn(row, 'Save…', lambda c=code: self._save_pedal_preset(c)).pack(side='left')
        self._mini_btn(row, 'Load…', lambda c=code: self._load_pedal_preset(c)).pack(side='left', padx=3)
        name = self._pedal_preset_name.get(code)
        lbl = tk.Label(row, text=(f'Preset: {name}' if name else ''), bg=BG, fg=(FG if name else DIM), font=(FF, 9))
        lbl.pack(side='left', padx=6)
        self._pedal_preset_labels = getattr(self, '_pedal_preset_labels', {})
        self._pedal_preset_labels[code] = lbl

    def _fx_reorder_row(self, parent, name):
        """Position in the chain, on the right of a pedal's page header: earlier / later, and which side of the amp.
        _relayout_pedals() keeps the label and the buttons in sync whenever the order changes."""
        row = tk.Frame(parent, bg=BG)
        row.pack(side='right')
        pos_var = tk.StringVar(value='')
        tk.Label(row, textvariable=pos_var, bg=BG, fg=DIM, font=(FF, 9)).pack(side='left', padx=(0, 6))
        side = self._mini_btn(row, '', lambda: self._toggle_fx_side(name), width_px=86)
        side.pack(side='left', padx=2)
        up = self._mini_btn(row, '◄ Earlier', lambda: self._move_fx(name, -1))
        up.pack(side='left', padx=2)
        down = self._mini_btn(row, 'Later ►', lambda: self._move_fx(name, 1))
        down.pack(side='left', padx=2)
        self._fx_rows[name] = dict(pos_var=pos_var, up=up, down=down, side=side)

    def _reset_pedal_order(self):
        self.amp.pedals.order = list(DEFAULT_PEDAL_ORDER)
        self._relayout_pedals()

    def _pedal_is_on(self, code):
        if code == AMP_MARKER or code in RIG_TILES:
            return True
        var = getattr(self, '_pedal_on_vars', {}).get(code)
        return bool(var.get()) if var is not None else bool(getattr(self.amp.pedals, code + '_on', False))

    def _set_pedal_on(self, code, value):
        _trail(f'pedal {code} on={value}')
        var = self._pedal_on_vars.get(code)
        if var is not None:
            var.set(value)
        setattr(self.amp.pedals, code + '_on', value)

    def _move_target(self, name, delta):
        """The order-list index of the pedal (or the amp) that `name` would hop over to go one step earlier (-1) or
        later (+1) in the chain you can see: switched-off pedals aren't in it, so they are skipped. None at the end."""
        order = self.amp.pedals.order
        i = order.index(name)
        j = i + delta
        while 0 <= j < len(order):
            if not self._pedal_is_on(name) or order[j] == AMP_MARKER or self._pedal_is_on(order[j]):
                return j
            j += delta
        return None

    def _move_fx(self, name, delta):
        """One step earlier / later in the chain. The 'amp' marker is part of the same list, so moving a pedal past
        it moves that pedal from before the amp to after it (or back)."""
        order = self.amp.pedals.order
        j = self._move_target(name, delta)
        if j is None:
            return
        target = order[j]
        order.remove(name)
        k = order.index(target)
        order.insert(k + 1 if delta > 0 else k, name)
        self._relayout_pedals()

    def _toggle_fx_side(self, name):
        """Send a pedal to the other side of the amp, placing it right next to the amp marker."""
        order = self.amp.pedals.order
        was_post = order.index(name) > order.index(AMP_MARKER)
        order.remove(name)
        a = order.index(AMP_MARKER)
        order.insert(a if was_post else a + 1, name)
        self._relayout_pedals()

    def _relayout_pedals(self):
        """Refresh everything that depends on the chain order: each page's position label and buttons, each board
        tile's PRE / POST tag, and the board layout. The order also holds the 'amp' marker, which splits the pedals
        into pre-amp and post-amp."""
        order = self.amp.pedals.order
        amp_i = order.index(AMP_MARKER) if AMP_MARKER in order else len(order)
        for idx, name in enumerate(order):
            if name == AMP_MARKER:
                continue
            post = idx > amp_i
            side_list = [n for n in (order[amp_i + 1:] if post else order[:amp_i]) if self._pedal_is_on(n)]
            row = self._fx_rows.get(name)
            if row is not None:
                if self._pedal_is_on(name):
                    row['pos_var'].set(f"{'Post' if post else 'Pre'}-amp · {side_list.index(name) + 1} of {len(side_list)}")
                else:
                    row['pos_var'].set(f"Off · {'post' if post else 'pre'}-amp")
                row['side'].configure(text=('◄ Pre-amp' if post else 'Post-amp ►'))
                row['up'].configure(state=('normal' if self._move_target(name, -1) is not None else 'disabled'))
                row['down'].configure(state=('normal' if self._move_target(name, 1) is not None else 'disabled'))
            tag = getattr(self, '_pedal_side_lbls', {}).get(name)
            if tag is not None:
                try:
                    tag[0].itemconfigure(tag[1], text=('POST' if post else 'PRE'), fill=(ACCENT if post else DIM))
                except tk.TclError:
                    pass
        self._layout_board()

    # ── the board ────────────────────────────────────────────

    _BOARD_CELL_W = 90   # px each pedal tile takes on the board, padding included (the gap between tiles carries the signal wire)
    _WIRE = '#7cc8ff'    # light blue: the signal path
    _LED_STRIP_H = 15    # the strip above each icon that holds the LED and the PRE/POST tag: nothing else is drawn there

    def _build_pedal_board(self, parent):
        """The board: one stompbox tile per pedal. Switched-on pedals sit on the chain in signal order, with the AMP
        block marking where the NAM amp, cab and EQ are; switched-off pedals wait in the tray below it. Click a
        tile to open its controls in the inspector, click its red dot to switch it on or off, drag it to reorder it
        or to move it between the chain and the tray. The LED lives in its own strip above the icon, so it never
        covers the pedal's artwork or any control."""
        self._pedal_icon_cells = {}
        self._pedal_led_ids = {}
        self._pedal_side_lbls = {}
        self._pedal_sum_lbls = {}
        self._pedal_tile_parts = {}
        self._board_layout_key = None
        self._drag = None
        # mute + reset + hint
        top = tk.Frame(parent, bg=BG)
        top.pack(fill='x', padx=8, pady=(8, 0))
        self.mute_var = tk.BooleanVar(value=self.amp.pedals.mute)
        tk.Checkbutton(top, text='MUTE  (silence the amp input to tune up)', variable=self.mute_var, bg=BG, fg=FG,
                       selectcolor='#2a3540', activebackground=BG, font=(FF, 9, 'bold'),
                       command=lambda: setattr(self.amp.pedals, 'mute', self.mute_var.get())).pack(side='left')
        self._mini_btn(top, 'Reset order', self._reset_pedal_order).pack(side='right')
        _ai_b = self._mini_btn(top, 'AI tone…', self._ai_open, width_px=84)
        _ai_b.pack(side='right', padx=(0, 6))
        self._tip(_ai_b, 'Describe a sound; get pedals and scenes')
        _amp_b = self._mini_btn(top, 'Amp & IRs', lambda: self._open_pedal('amp'), width_px=92)
        _amp_b.pack(side='right', padx=(0, 6))
        self._tip(_amp_b, 'Open the amp capture and cabinet IRs')
        _eq_b = self._mini_btn(top, 'EQ', lambda: self._open_pedal('eq'), width_px=44)
        _eq_b.pack(side='right', padx=(0, 6))
        self._tip(_eq_b, 'Open the 5-band EQ (after the amp and cab)')
        if getattr(self, '_ms50g', None) is not None:
            _ms_p = self._mini_btn(top, 'MS-50G profiles…', self._ms50g_manage_dialog, width_px=128)
            _ms_p.pack(side='right', padx=(0, 6))
            self._tip(_ms_p, 'See the 50 profiles on the Zoom MS-50G and the amps and cabs SoloTone put there')
            _ms_b = self._mini_btn(top, 'Send to MS-50G…', self._ms50g_send_dialog, width_px=124)
            _ms_b.pack(side='right', padx=(0, 6))
            self._tip(_ms_b, 'Put the loaded amp capture (and cab IRs, if any) on an MS-50G profile; asks before overwriting')
        if not HAS_PIL:
            return
        strip = tk.Frame(parent, bg=PANEL)
        strip.pack(fill='x', padx=8, pady=6)
        self._board_frame = strip
        strip.bind('<Configure>', lambda e: self._layout_board())
        self._chain_hdr = tk.Label(strip, text='  Chain · the blue line is the signal path, left to right · click a pedal to open it, drag to move it',
                                   bg='#1a2128', fg=ACCENT, font=(FF, 9, 'bold'), anchor='w')
        self._tray_hdr = tk.Label(strip, text='  Inactive · drag a pedal onto the chain to switch it on',
                                  bg='#1a2128', fg=ACCENT, font=(FF, 9, 'bold'), anchor='w')
        self._tray_empty = tk.Label(strip, text='Every pedal is on the chain.', bg=PANEL, fg=DIM, font=(FF, 9))
        self._board_marker = tk.Frame(strip, bg=ACCENT, width=3)
        w, h = PEDAL_ICON_SIZE
        self._fixed_sum_lbls = {}
        self._fixed_photos = {}
        self._fixed_tile(strip, 'input')
        self._fixed_tile(strip, 'output')
        self._fixed_tile(strip, 'eq')
        for code in self.amp.pedals.order:
            if code == AMP_MARKER:
                self._fixed_tile(strip, AMP_MARKER)
                continue
            cell = tk.Frame(strip, bg=PANEL, highlightthickness=2, highlightbackground=PANEL)
            photo = _get_pedal_icon_photo(code)
            if photo is None:
                continue
            led_c = tk.Canvas(cell, width=w, height=self._LED_STRIP_H, bg=PANEL, highlightthickness=0, cursor='hand2')
            led_c.pack()
            tag = led_c.create_text(3, self._LED_STRIP_H // 2, text='', anchor='w', fill=DIM, font=(FF, 7))
            led = led_c.create_oval(w - 16, 2, w - 4, self._LED_STRIP_H - 1, outline='#2c2c2c')
            led_c.bind('<Button-1>', lambda e, c=code: self._toggle_pedal_on_from_strip(c))
            c = tk.Canvas(cell, width=w, height=h, bg=PANEL, highlightthickness=0, cursor='hand2')
            c.pack()
            img = c.create_image(0, 0, anchor='nw', image=photo)
            name_lbl = tk.Label(cell, text=PEDAL_BOARD_NAMES.get(code, code), bg=PANEL, fg=FG, font=(FF, 8, 'bold'))
            name_lbl.pack()
            sum_lbl = tk.Label(cell, text='', bg=PANEL, fg=DIM, font=(FF, 8))
            sum_lbl.pack()
            for wdg in (c, name_lbl, sum_lbl):
                wdg.bind('<ButtonPress-1>', lambda e, cd=code: self._tile_press(cd, e))
                wdg.bind('<B1-Motion>', lambda e, cd=code: self._tile_motion(cd, e))
                wdg.bind('<ButtonRelease-1>', lambda e, cd=code: self._tile_release(cd, e))
            self._pedal_icon_cells[code] = cell
            self._pedal_side_lbls[code] = (led_c, tag)
            self._pedal_sum_lbls[code] = sum_lbl
            self._pedal_led_ids[code] = (led_c, led)
            self._pedal_tile_parts[code] = (c, img, name_lbl)
        self._refresh_all_pedal_leds()
        self._refresh_board_summaries()
        self._refresh_board_selection()
        if not getattr(self, '_board_poll_started', False):
            self._board_poll_started = True
            self._poll_board()

    def _fixed_tile(self, strip, code):
        """The Input, Amp and Output blocks of the chain: a rounded dark tile in the signal-path blue (the amp in the
        accent colour) that opens its page in the inspector. Not a pedal: no LED and nothing to drag."""
        w, h = PEDAL_ICON_SIZE
        col = ACCENT if code == AMP_MARKER else self._WIRE
        cell = tk.Frame(strip, bg=PANEL, highlightthickness=2, highlightbackground=PANEL)
        tk.Frame(cell, bg=PANEL, height=self._LED_STRIP_H).pack()
        c = tk.Canvas(cell, width=w, height=h, bg=PANEL, highlightthickness=0, cursor='hand2')
        c.pack()
        if HAS_PIL:
            ph = ImageTk.PhotoImage(_rounded_rect_image((w, h), 10, '#12171b', col, 2))
            _UI_IMAGE_REFS.append(ph)
            self._fixed_photos[code] = ph
            c.create_image(0, 0, anchor='nw', image=ph)
        else:
            c.create_rectangle(2, 2, w - 2, h - 2, fill='#151515', outline=col, width=2)
        if code == AMP_MARKER:
            c.create_oval(w // 2 - 14, 10, w // 2 + 14, 38, outline=col, width=2)
            c.create_oval(w // 2 - 5, 19, w // 2 + 5, 29, fill=col, outline='')
            c.create_text(w // 2, h - 22, text='AMP', fill=col, font=(FF, 10, 'bold'))
            c.create_text(w // 2, h - 9, text='NAM · CAB', fill=DIM, font=(FF, 7))
        elif code == 'eq':                                   # five little faders
            for i, hh in enumerate((16, 24, 10, 22, 14)):
                x = w // 2 - 20 + i * 10
                c.create_line(x, 8, x, 40, fill='#2c3640', width=2)
                c.create_rectangle(x - 3, 40 - hh - 3, x + 3, 40 - hh + 3, fill=col, outline='')
            c.create_text(w // 2, h - 22, text='EQ', fill=col, font=(FF, 10, 'bold'))
            c.create_text(w // 2, h - 9, text='5 band', fill=DIM, font=(FF, 7))
        else:
            c.create_oval(w // 2 - 14, 10, w // 2 + 14, 38, outline=col, width=2)
            c.create_text(w // 2, 24, text=('IN' if code == 'input' else 'OUT'), fill=col, font=(FF, 10, 'bold'))
            c.create_text(w // 2, h - 22, text=('GUITAR' if code == 'input' else 'SPEAKER'), fill=col, font=(FF, 8, 'bold'))
            c.create_text(w // 2, h - 9, text=('gate · hum' if code == 'input' else 'level'), fill=DIM, font=(FF, 7))
        name_lbl = tk.Label(cell, text=RIG_TILES[code][0], bg=PANEL, fg=col, font=(FF, 8, 'bold'))
        name_lbl.pack()
        sum_lbl = tk.Label(cell, text='', bg=PANEL, fg=DIM, font=(FF, 8))
        sum_lbl.pack()
        for wdg in (c, name_lbl, sum_lbl):
            wdg.bind('<ButtonRelease-1>', lambda e, cd=code: self._fixed_tile_click(cd))
        self._pedal_icon_cells[code] = cell
        self._fixed_sum_lbls[code] = sum_lbl

    def _fixed_tile_click(self, code):
        if self._insp_open and self._insp_sel == code:
            self._insp_close_all()
        else:
            self._open_pedal(code)

    @staticmethod
    def _with_eq(names):
        """The EQ tile sits right after the Amp in the chain (that is where it processes: after the amp and the cab)."""
        out = []
        for n in names:
            out.append(n)
            if n == AMP_MARKER:
                out.append('eq')
        return out

    def _layout_board(self):
        """Place the tiles: the chain (switched-on pedals and the AMP, in signal order) on a wrapping grid, then the
        tray of switched-off pedals. Cheap to call repeatedly: it only re-grids when the number of columns, the order
        or the on/off states have changed."""
        frame = getattr(self, '_board_frame', None)
        cells = getattr(self, '_pedal_icon_cells', {})
        if frame is None or not cells:
            return
        try:
            cols = max(1, frame.winfo_width() // self._BOARD_CELL_W)
        except tk.TclError:
            return
        order = [n for n in self.amp.pedals.order if n in cells]
        chain = ['input'] + self._with_eq([n for n in order if self._pedal_is_on(n)]) + ['output']
        tray = [n for n in order if not self._pedal_is_on(n)]
        key = (cols, tuple(chain), tuple(tray))
        if key == getattr(self, '_board_layout_key', None):
            return
        self._board_layout_key = key
        for cell in cells.values():
            cell.grid_forget()
        for w in (self._chain_hdr, self._tray_hdr, self._tray_empty):
            w.grid_forget()
        r = 0
        self._chain_hdr.grid(row=r, column=0, columnspan=cols, sticky='ew', padx=2, pady=(2, 3))
        r += 1
        for i, name in enumerate(chain):
            cells[name].grid(row=r + i // cols, column=i % cols, padx=9, pady=4, sticky='n')
        r += (len(chain) + cols - 1) // cols
        self._tray_hdr.grid(row=r, column=0, columnspan=cols, sticky='ew', padx=2, pady=(8, 3))
        r += 1
        if tray:
            for i, name in enumerate(tray):
                cells[name].grid(row=r + i // cols, column=i % cols, padx=9, pady=4, sticky='n')
        else:
            self._tray_empty.grid(row=r, column=0, columnspan=cols, sticky='w', padx=6, pady=8)
        self._board_wire_later()
        self._insp_fit_later()

    # ── the signal wire ──────────────────────────────────────

    def _board_wire_later(self):
        if not getattr(self, '_wire_pending', False):
            self._wire_pending = True
            self.after(40, self._draw_board_wire)       # a short debounce: the tiles have settled by then

    def _draw_board_wire(self):
        """A light-blue line through the chain in signal order: from the guitar into the first pedal, along the row,
        wrapping to the next row at the edge, and out of the last. It is built from thin frames laid in the gaps
        between the tiles (a Tk canvas cannot draw behind the tiles and show between them), so it never covers a
        pedal's artwork or controls. Pedals in the tray are not on the path."""
        self._wire_pending = False
        if getattr(self, '_wire_drawing', False):
            return
        self._wire_drawing = True
        try:
            self._draw_board_wire_now()
        finally:
            self._wire_drawing = False

    def _draw_board_wire_now(self):
        frame = getattr(self, '_board_frame', None)
        for w in getattr(self, '_wire_parts', []):
            try:
                w.destroy()
            except tk.TclError:
                pass
        self._wire_parts = []
        cells = getattr(self, '_pedal_icon_cells', {})
        if frame is None or not cells:
            return
        try:
            chain = ['input'] + self._with_eq([n for n in self.amp.pedals.order if n in cells and self._pedal_is_on(n)]) + ['output']
            if 'input' not in cells or 'output' not in cells:
                return
            fx, fy = frame.winfo_rootx(), frame.winfo_rooty()

            def icon(name):
                cell = cells[name]
                if name == AMP_MARKER or name in RIG_TILES:
                    return next(c for c in cell.winfo_children() if isinstance(c, tk.Canvas))
                return self._pedal_tile_parts[name][0]

            def geo(name):
                c, cell = icon(name), cells[name]
                return dict(l=c.winfo_rootx() - fx, r=c.winfo_rootx() - fx + c.winfo_width(),
                            y=c.winfo_rooty() - fy + c.winfo_height() // 2,
                            cl=cell.winfo_rootx() - fx, cr=cell.winfo_rootx() - fx + cell.winfo_width(),
                            top=cell.winfo_rooty() - fy, bot=cell.winfo_rooty() - fy + cell.winfo_height(),
                            row=int(cell.grid_info().get('row', 0)))
            G = {n: geo(n) for n in chain}
            col = self._WIRE
            T = 2                                                   # line thickness

            def bar(x0, y0, x1, y1):
                x0, x1, y0, y1 = min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1)
                f = tk.Frame(frame, bg=col)
                f.place(x=x0, y=y0, width=max(T, x1 - x0), height=max(T, y1 - y0))
                self._wire_parts.append(f)

            def arrow(x, y):                                        # points right, tip at x
                c = tk.Canvas(frame, width=8, height=10, bg=PANEL, highlightthickness=0)
                c.create_polygon(0, 0, 8, 5, 0, 10, fill=col, outline='')
                c.place(x=x - 8, y=y - 4)
                self._wire_parts.append(c)

            def dot(x, y):
                c = tk.Canvas(frame, width=8, height=8, bg=PANEL, highlightthickness=0)
                c.create_oval(0, 0, 7, 7, fill=col, outline='')
                c.place(x=x - 4, y=y - 3)
                self._wire_parts.append(c)
            first, last = G[chain[0]], G[chain[-1]]
            dot(4, first['y'])                                       # the guitar
            bar(4, first['y'] - 1, first['l'], first['y'] + 1)
            arrow(first['l'], first['y'])
            for a, b in zip(chain, chain[1:]):
                ga, gb = G[a], G[b]
                if ga['row'] == gb['row']:
                    bar(ga['r'], ga['y'] - 1, gb['l'], ga['y'] + 1)
                    arrow(gb['l'], gb['y'])
                else:                                                # wrap: out the right of the row, back to the left of the next
                    row_bot = max(g['bot'] for g in G.values() if g['row'] == ga['row'])
                    next_top = min(g['top'] for g in G.values() if g['row'] == gb['row'])
                    ymid = (row_bot + next_top) // 2
                    xr, xl = ga['cr'] + 4, gb['cl'] - 4
                    bar(ga['r'], ga['y'] - 1, xr + 1, ga['y'] + 1)
                    bar(xr, ga['y'], xr + 1, ymid + 1)
                    bar(min(xl, xr), ymid, max(xl, xr) + 1, ymid + 1)
                    bar(xl, ymid, xl + 1, gb['y'] + 1)
                    bar(xl, gb['y'] - 1, gb['l'], gb['y'] + 1)
                    arrow(gb['l'], gb['y'])
            end = min(last['cr'] + 4, frame.winfo_width() - 14)
            bar(last['r'], last['y'] - 1, end, last['y'] + 1)
            arrow(end + 8, last['y'])                                # out to the speaker / interface
        except (tk.TclError, StopIteration, KeyError):
            pass

    # ── dragging tiles ───────────────────────────────────────

    def _tile_press(self, code, event):
        self._drag = dict(code=code, x0=event.x_root, y0=event.y_root, active=False, ghost=None)

    def _tile_motion(self, code, event):
        d = self._drag
        if not d or d['code'] != code:
            return
        if not d['active']:
            if abs(event.x_root - d['x0']) + abs(event.y_root - d['y0']) < 6:
                return
            d['active'] = True
            self._drag_start_ghost(d, code)
        d['ghost'].geometry(f'+{event.x_root + 12}+{event.y_root + 8}')
        self._drag_show_target(code, self._drop_target(code, event))

    def _tile_release(self, code, event):
        d, self._drag = self._drag, None
        if not d or d['code'] != code:
            return
        if not d['active']:
            if self._insp_open and self._insp_sel == code:
                self._insp_close_all()          # clicking the pedal that is showing closes the panel
            else:
                self._open_pedal(code)
            return
        target = self._drop_target(code, event)
        self._drag_cleanup(d)
        if target is not None:
            self._drop_pedal(code, *target)

    def _drag_start_ghost(self, d, code):
        try:
            g = tk.Toplevel(self)
            g.overrideredirect(True)
            g.attributes('-topmost', True)
            try:
                g.attributes('-alpha', 0.8)
            except tk.TclError:
                pass
            photo = _get_pedal_icon_photo(code)
            tk.Label(g, image=photo, bg=PANEL, bd=0).pack()
            d['ghost'] = g
        except tk.TclError:
            d['ghost'] = None
        if d['ghost'] is None:
            d['active'] = False

    def _drag_cleanup(self, d):
        g = d.get('ghost')
        if g is not None:
            try:
                g.destroy()
            except tk.TclError:
                pass
        try:
            self._board_marker.place_forget()
            self._tray_hdr.configure(bg='#1a2128', fg=ACCENT)
        except (tk.TclError, AttributeError):
            pass

    def _drop_target(self, code, event):
        """('chain', index among the other chain tiles) or ('tray', None) for the pointer's position, or None outside."""
        strip = self._board_frame
        px, py = event.x_root - strip.winfo_rootx(), event.y_root - strip.winfo_rooty()
        if not (0 <= px <= strip.winfo_width() and 0 <= py <= strip.winfo_height()):
            return None
        if py >= self._tray_hdr.winfo_y():
            return ('tray', None)
        i = 0
        for name in self._chain_others(code):
            cell = self._pedal_icon_cells[name]
            if py > cell.winfo_y() + cell.winfo_height():
                i += 1
            elif px > cell.winfo_x() + cell.winfo_width() // 2:
                i += 1
        return ('chain', i)

    def _chain_others(self, code):
        return [n for n in self.amp.pedals.order if n != code and n in self._pedal_icon_cells and self._pedal_is_on(n)]

    def _drag_show_target(self, code, target):
        self._tray_hdr.configure(bg=(ACCENT if target and target[0] == 'tray' else '#1a2128'),
                                 fg=(ACCENT_DARK if target and target[0] == 'tray' else ACCENT))
        if not target or target[0] != 'chain':
            self._board_marker.place_forget()
            return
        others = self._chain_others(code)
        i = target[1]
        if not others:
            self._board_marker.place_forget()
            return
        if i < len(others):
            cell = self._pedal_icon_cells[others[i]]
            x = cell.winfo_x() - 4
        else:
            cell = self._pedal_icon_cells[others[-1]]
            x = cell.winfo_x() + cell.winfo_width() + 1
        self._board_marker.place(x=x, y=cell.winfo_y(), width=3, height=cell.winfo_height())
        self._board_marker.lift()

    def _drop_pedal(self, code, zone, idx):
        _trail(f'drop pedal {code} on {zone} {idx}')
        """Apply a drop: onto the chain at position idx (switching the pedal on), or onto the tray (switching it off)."""
        order = self.amp.pedals.order
        if zone == 'chain':
            others = self._chain_others(code)
            idx = max(0, min(idx, len(others)))
            order.remove(code)
            if idx >= len(others):
                order.insert(order.index(others[-1]) + 1, code)
            else:
                order.insert(order.index(others[idx]), code)
            if not self._pedal_is_on(code):
                self._set_pedal_on(code, True)
        elif self._pedal_is_on(code):
            self._set_pedal_on(code, False)
        self._relayout_pedals()

    # ── tile state ───────────────────────────────────────────

    def _refresh_board_summaries(self):
        p = self.amp.pedals
        fixed = getattr(self, '_fixed_sum_lbls', {})
        try:
            nam = pathlib.Path(self._current_nam_path).stem if getattr(self, '_current_nam_path', None) else 'no model'
            texts = {'input': f'{self.in_gain_sl.get():+.0f} dB',
                     AMP_MARKER: (nam if len(nam) <= 15 else nam[:14] + '…'),
                     'eq': 'on' if self.amp.eq_on else 'off',
                     'output': f'master {self.master_sl.get():+.0f}'}
            for code, lbl in fixed.items():
                if code in texts and lbl.cget('text') != texts[code]:
                    lbl.configure(text=texts[code])
        except (tk.TclError, AttributeError):
            pass
        for code, lbl in list(getattr(self, '_pedal_sum_lbls', {}).items()):
            try:
                text = PEDAL_BOARD_SUMMARY(code, p)
                if lbl.cget('text') != text:
                    lbl.configure(text=text)
            except tk.TclError:
                pass

    def _poll_board(self):
        """Keep each tile's type/setting text current, whatever changed it (a slider, a MIDI knob, a mode-cycle pad,
        a profile load)."""
        self._refresh_board_summaries()
        self.after(400, self._poll_board)

    def _refresh_board_selection(self):
        """Outline the tile of the pedal that is showing in the inspector."""
        shown = self._insp_sel if getattr(self, '_insp_open', None) else None
        for code, cell in getattr(self, '_pedal_icon_cells', {}).items():
            try:
                cell.configure(highlightbackground=(ACCENT if code == shown else PANEL))
            except tk.TclError:
                pass

    def _on_section_toggled(self):
        self._refresh_board_selection()

    def _toggle_pedal_on_from_strip(self, code):
        """Flip a pedal on or off from its board LED: the same variable and attribute write as its own Enabled
        checkbox, so MIDI/LED feedback, Tone Profile saving and everything else that watches the pedal can't tell."""
        v = self._pedal_on_vars.get(code)
        if v is None:
            return
        self._set_pedal_on(code, not v.get())

    def _update_pedal_led(self, code):
        entry = getattr(self, '_pedal_led_ids', {}).get(code)
        if entry is None:
            return
        canvas, led_id = entry
        var = getattr(self, '_pedal_on_vars', {}).get(code)
        on = bool(var.get()) if var is not None else bool(getattr(self.amp.pedals, code + '_on'))
        # Deliberately RED rather than ACCENT: a lit pedal should read as "hot" whatever accent colour is chosen.
        canvas.itemconfig(led_id, fill=(RED if on else '#3a3a3a'),
                          outline=(_scale_color(RED, 0.4) if on else '#2c2c2c'))
        parts = getattr(self, '_pedal_tile_parts', {}).get(code)
        if parts is not None:
            c, img, name_lbl = parts
            try:
                c.itemconfigure(img, image=_get_pedal_icon_photo(code, dim=not on))
                name_lbl.configure(fg=(FG if on else DIM))
            except tk.TclError:
                pass
        self.after_idle(self._relayout_pedals)      # moves the tile between the chain and the tray
        self._lpd8_refresh_leds()

    def _refresh_all_pedal_leds(self):
        for code in list(getattr(self, '_pedal_led_ids', {}).keys()):
            self._update_pedal_led(code)

    def _rotary_toggle_speed(self):
        """MIDI / footswitch: Slow <-> Fast (from Brake it goes to Slow), and move the on-screen Speed radio with it."""
        p = self.amp.pedals
        new = 'fast' if p.rotary_speed == 'slow' else 'slow'
        p.rotary_speed = new
        self._pedal_widget_sync('rotary_speed', new)
        return new

    def _wah_refresh_ui(self):
        mode = self.wah_mode_var.get()
        self.wah_manual_frame.pack_forget()
        self.wah_auto_frame.pack_forget()
        self.wah_env_frame.pack_forget()
        if mode == 'auto':
            self.wah_auto_frame.pack(fill='x', padx=0, pady=0)
        elif mode == 'envelope':
            self.wah_env_frame.pack(fill='x', padx=0, pady=0)
        else:
            self.wah_manual_frame.pack(fill='x', padx=10, pady=2)

    def _rev_refresh_ui(self):
        """The Tail card (Decay / Damping) is for Plate, Spring and Cloud only."""
        page = getattr(self, '_rev_page', None)
        if page is not None:
            page.flow.set_visible(self.rev_extra_frame, self.rev_type_var.get() != 'room')
            page.flow.set_visible(self.rev_shimmer_card, self.rev_type_var.get() == 'shimmer')

    def _dly_refresh_ui(self):
        linked = self.dly_link_var.get()
        if linked:
            self.dly_time_frame.pack_forget()
            self.dly_note_frame.pack(fill='x', padx=10, pady=2)
        else:
            self.dly_note_frame.pack_forget()
            self.dly_time_frame.pack(fill='x', padx=10, pady=2)

    def _poll_dly_bpm(self):
        """Keep the note-value ms display updated as BPM changes."""
        if self.dly_link_var.get():
            bpm = self.metro.bpm
            beat = 60.0 / max(1, bpm)
            ms = {'dotted8': beat*750, 'quarter': beat*1000, 'half': beat*2000
                  }.get(self.dly_note_var.get(), beat*750)
            self.dly_note_ms.configure(text=f'({ms:.0f} ms at {bpm} BPM)')
        self.after(200, self._poll_dly_bpm)

    def _close(self):
        if not self._confirm_unsaved():
            return
        if (getattr(self, 'confirm_quit_var', None) and self.confirm_quit_var.get()
                and self.amp.running):
            if not messagebox.askyesno('Quit SoloTone',
                                        'The amp is still running. Quit anyway?'):
                return
        self._save_session()
        try:
            if self._live_state in ('live', 'starting'):
                self._live_q.put(('stop',))
                th = getattr(self, '_live_thread', None)
                if th is not None:
                    th.join(15.0)                      # let it put the pedal back on its own preset before the program exits
        except Exception:
            pass
        try:
            if self._rec is not None:
                self._rec_stop()
        except Exception:
            pass
        try:
            self.metro.stop(); self.tuner.stop()
            self.tone.stop();  self.amp.stop()
            self.looper.clear_all()
            self.midi_ctrl.close()
        except: pass
        self.destroy()


if __name__ == '__main__':
    app = App()
    app.mainloop()
