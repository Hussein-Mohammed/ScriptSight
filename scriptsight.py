"""
GUI Image Explorer: Filter and preview images based on JSON annotations.
Requirements: PySimpleGUI (4.60 or newer), Pillow. See requirements.txt.
"""
import ctypes
import gc
import hashlib
import json
import math
import os
import queue
import re
import shutil
import stat
import statistics
import sys
import threading
import time
import tkinter as tk
from array import array
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from functools import lru_cache
from pathlib import Path, PureWindowsPath
from tkinter import font as tkfont, ttk
from typing import NamedTuple

try:
    import PySimpleGUI as sg
except ImportError:
    import FreeSimpleGUI as sg  # drop-in replacement with the same interface

from PIL import Image, ImageDraw, ImageFont, ImageTk, JpegImagePlugin

# Large scans are expected here, so raise Pillow's "decompression bomb" limit
Image.MAX_IMAGE_PIXELS = 500_000_000

# Every colour rgb_to_label() can return, in the order used for output folder names
COLOR_LABELS = ['black', 'grey', 'blue', 'red', 'white', 'green']


# ---- Configuration ----
def app_folder():
    # if frozen by PyInstaller, sys.executable is the .exe
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    # running as a normal script
    return Path(__file__).resolve().parent


def data_folder():
    """Folder for config.json, the thumbnail cache and the default output.

    This is the application folder. If that is read-only (e.g. Program Files),
    'ScriptSight' in the user's home folder is used instead.
    """
    for folder in (SCRIPT_DIR, Path.home() / 'ScriptSight'):
        probe = folder / f'.write_test_{os.getpid()}'
        try:
            folder.mkdir(exist_ok=True)
            probe.touch()
            probe.unlink()
            return folder
        except OSError:
            continue
    return SCRIPT_DIR


SCRIPT_DIR = app_folder()
DATA_DIR = data_folder()
CONFIG_PATH = DATA_DIR / 'config.json'
DEFAULT_CONFIG = {
    'json_folder': '',
    'img_folder': '',
    'out_folder': '',
    'thumb_size': 128,
    'min_score': 0.0,
    'min_area': 0.0,
    'cache_folder': '.thumb_cache',
    'cache_enabled': False,
    'show_tool_labels': True,

    # colour classification (tweak in config.json)
    'lab_c_grey': 20.0,  # ↓ chroma → grey/black/white
    'lab_l_black': 30.0,  # ≤ black
    'lab_l_white': 99.0,  # ≥ white
    'basic_colors': ['black', 'grey', 'white', 'red', 'green', 'blue'],

    'window_size': None,  # [width, height] of the last session
}
GLOBAL_CFG = DEFAULT_CONFIG.copy()


def read_json(path, object_hook=None):
    """Parse a JSON file saved as UTF-8 (with or without BOM) or in the Windows code page."""
    raw = Path(path).read_bytes()
    try:
        return json.loads(raw, object_hook=object_hook)
    except UnicodeDecodeError:
        return json.loads(raw.decode('cp1252', errors='replace'), object_hook=object_hook)


def _check_setting(key, value):
    """Return ``value`` converted to the type expected for ``key``, or raise an error."""
    limits = {'thumb_size': (64, 256), 'min_score': (0, 1), 'min_area': (0, 5)}
    default = DEFAULT_CONFIG.get(key)
    if isinstance(default, bool):
        if isinstance(value, str):
            return {'true': True, 'false': False}[value.strip().lower()]
        return bool(value)
    if isinstance(default, (int, float)):
        low, high = limits.get(key, (-math.inf, math.inf))
        return type(default)(min(max(float(value), low), high))
    if isinstance(default, str):
        if any(ord(ch) < 32 for ch in value):  # "C:\temp" typed with a single backslash
            raise ValueError('control character in path')
        return value
    if key == 'basic_colors':
        return [c for c in value if c in COLOR_LABELS] or default
    if key == 'window_size' and value is not None:
        width, height = value
        return [int(width), int(height)]
    return value


def load_config():
    """Return the settings and a message about anything in config.json that was ignored."""
    path = CONFIG_PATH if CONFIG_PATH.exists() else SCRIPT_DIR / 'config.json'
    cfg = DEFAULT_CONFIG.copy()
    if not path.exists():
        return cfg, ''
    try:
        cfg.update(read_json(path))
    except (OSError, ValueError, TypeError) as err:
        backup = CONFIG_PATH.with_name('config.json.bak')
        try:
            shutil.copyfile(path, backup)
            note = f'A copy was kept as {backup.name}.'
        except OSError:
            note = ''
        return cfg, (f'config.json could not be read, so default settings are used. {note}\n\n{err}\n\n'
                     'Windows paths in this file need / or \\\\ instead of a single \\.')
    ignored = []
    for key in DEFAULT_CONFIG:
        try:
            cfg[key] = _check_setting(key, cfg[key])
        except (KeyError, TypeError, ValueError, OverflowError):
            cfg[key] = DEFAULT_CONFIG[key]
            ignored.append(key)
    if ignored:
        return cfg, 'These values in config.json are not valid and were ignored: ' + ', '.join(ignored)
    return cfg, ''


def save_config(cfg):
    data = {**DEFAULT_CONFIG, **cfg}
    partial = CONFIG_PATH.with_name('config.json.part')
    try:
        partial.write_text(json.dumps(data, indent=4), encoding='utf-8')
        os.replace(partial, CONFIG_PATH)
    except OSError:
        pass  # settings are not worth interrupting the user for


def cache_folder(cfg):
    """Thumbnail cache folder, or None when caching is switched off."""
    if not cfg['cache_enabled']:
        return None
    # earlier versions stored a dated sub-folder of .thumb_cache in config.json
    if not cfg['cache_folder'] or '.thumb_cache' in Path(cfg['cache_folder']).parts:
        return DATA_DIR / '.thumb_cache'
    return DATA_DIR / cfg['cache_folder']


def clean_path(text):
    """Strip blanks and the quotes added by 'Copy as path' in Windows Explorer."""
    text = text.strip()
    if len(text) > 1 and text[0] == text[-1] == '"':
        text = text[1:-1].strip()
    return text


# ---- Colours ----
def parse_color(code):
    """Return 'R-G-B' as a tuple. Codes that cannot be read count as white."""
    try:
        parts = code if isinstance(code, (list, tuple)) else re.split('[-,]', code)
        r, g, b = (min(max(int(float(p)), 0), 255) for p in parts)
        return r, g, b
    except (TypeError, ValueError, OverflowError):
        return 255, 255, 255


@lru_cache(maxsize=None)
def rgb_to_label(rgb):
    """Classify an (R, G, B) tuple as one of COLOR_LABELS, using the CIELAB colour space."""

    def srgb_to_lin(u):
        u = u / 255.0
        return u / 12.92 if u <= 0.04045 else ((u + 0.055) / 1.055) ** 2.4

    R, G, B = map(srgb_to_lin, rgb)

    # RGB -> XYZ (D65)
    X = 0.4124564 * R + 0.3575761 * G + 0.1804375 * B
    Y = 0.2126729 * R + 0.7151522 * G + 0.0721750 * B
    Z = 0.0193339 * R + 0.1191920 * G + 0.9503041 * B

    # XYZ -> Lab
    Xn, Yn, Zn = 0.95047, 1.00000, 1.08883

    def f(t):
        return t ** (1 / 3) if t > 0.008856 else (7.787 * t + 16 / 116)

    fx, fy, fz = f(X / Xn), f(Y / Yn), f(Z / Zn)
    L = 116 * fy - 16
    a = 500 * (fx - fy)
    b_ = 200 * (fy - fz)

    if math.hypot(a, b_) < GLOBAL_CFG['lab_c_grey']:
        if L <= GLOBAL_CFG['lab_l_black']:
            return 'black'
        if L >= GLOBAL_CFG['lab_l_white']:
            return 'white'
        return 'grey'

    h = math.degrees(math.atan2(b_, a)) % 360.0

    def angdist(x, c):
        d = abs(x - c) % 360.0
        return min(d, 360.0 - d)

    hues = {'red': 0.0, 'green': 135.0, 'blue': 270.0}
    return min(hues, key=lambda k: angdist(h, hues[k]))


# ---- Reading the JSON files ----
class Word(NamedTuple):
    """One annotated text region."""
    score: float
    area: float
    tool: str
    orient: str
    color_code: object  # 'R-G-B', or None if the JSON has no colour
    segmentation: object  # polygons in pixels of the image file


class Page(NamedTuple):
    """One page image with its words."""
    notebook: str  # name of the JSON file and of the image folder
    name: str
    words: list
    path: str = ''  # image file, filled in once it has been found


class FilterResult(NamedTuple):
    pages: list  # matching pages whose image file exists
    total: int  # number of pages in all JSON files
    missing: list  # matching pages without an image file
    problems: list  # messages about JSON files that could not be used
    tools: list
    orients: list
    shape: tuple  # of the thumbnails, see thumbnail_shape()


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _compact_polygons(obj):
    """Store the polygons of an annotation as arrays, which need far less memory than lists."""
    if isinstance(obj.get('segmentation'), list):
        try:
            obj['segmentation'] = [array('d', polygon) for polygon in obj['segmentation']]
        except (TypeError, OverflowError):
            pass  # not a list of polygons; word_polygons() deals with it
    return obj


def _read_notebook(path):
    """Return the pages of one JSON file and a list of problems found in it."""
    data = read_json(path, _compact_polygons)
    if not isinstance(data, dict):
        raise ValueError('not a computational visual catalogue')

    words = {}
    for ann in data.get('annotations') or []:
        if 'page_position' in ann:  # describes the page crop, not a word
            continue
        words.setdefault(ann.get('image_id'), []).append(Word(
            score=_number(ann.get('score')),
            area=_number(ann.get('area')),
            tool=sys.intern(str(ann.get('writing_tool') or '').lower()),
            orient=sys.intern(str(ann.get('orientation') or '').lower()),
            color_code=(ann['color_code'] or '-') if 'color_code' in ann else None,  # '-' counts as white
            segmentation=ann.get('segmentation'),
        ))

    pages = []
    known = set()
    for img in data.get('images') or []:
        known.add(img['id'])
        pages.append(Page(
            notebook=path.stem,
            name=PureWindowsPath(img['file_name']).name,  # accepts both / and \
            words=words.get(img['id'], []),
        ))

    unknown = sum(len(found) for image_id, found in words.items() if image_id not in known)
    problems = [f'{path.name}: {unknown} annotations belong to no listed image'] if unknown else []
    return pages, problems


# JSON file path -> ((modification time, size), pages, problems)
_NOTEBOOK_CACHE = {}


def load_notebooks(json_folder, job=None):
    """Read all JSON files of a folder, reusing files that have not changed.

    Returns the pages of all files and a list of problems. A file that cannot be
    used is reported there and does not affect the others.
    """
    # upper() gives the order in which Windows lists the files
    files = sorted(Path(json_folder).glob('*.json'), key=lambda p: p.name.upper())
    files = [f for f in files if not f.name.startswith('._')]  # macOS leftovers on shared drives
    pages, problems = [], []
    for i, path in enumerate(files):
        if job:
            if job.cancelled.is_set():
                return pages, problems
            job.progress(i, len(files))
        try:
            info = path.stat()
            version = (info.st_mtime_ns, info.st_size)
            entry = _NOTEBOOK_CACHE.get(path)
            if not entry or entry[0] != version:
                entry = (version, *_read_notebook(path))
                _NOTEBOOK_CACHE[path] = entry
        except Exception as err:  # any malformed content: report it and go on
            problems.append(f'{path.name}: {type(err).__name__}: {err}')
            continue
        pages.extend(entry[1])
        problems.extend(entry[2])

    # forget files of other folders
    for path in set(_NOTEBOOK_CACHE) - set(files):
        _NOTEBOOK_CACHE.pop(path, None)
    return pages, problems


def gather_properties(pages):
    """Return the writing tools and orientations that occur on the pages."""
    tools, orients = set(), set()
    for page in pages:
        for word in page.words:
            tools.add(word.tool)
            orients.add(word.orient)
    return sorted(tools - {''}), sorted(orients - {''})


# ---- Filtering ----
def list_files(folder):
    try:
        return {os.path.normcase(name) for name in os.listdir(folder)}
    except OSError:
        return set()


def find_image_file(folder, files, name):
    """Return the image path for a file name from the JSON, or None.

    The file with exactly this name comes first if it is one of the usual image types,
    then the same name with another extension. ``files`` is the result of list_files(folder).
    """
    stem, ext = os.path.splitext(name)
    types = ['.jpg', '.png', '.jpeg', '.tif', '.tiff', '.bmp', '.webp']
    if ext.lower() in types:
        types.insert(0, ext.lower())
    for candidate in [stem + other for other in types] + [name]:
        if os.path.normcase(candidate) in files:
            return os.path.join(folder, candidate)
    return None


def thumbnail_shape(pages):
    """Return the width and height that thumbnails of these pages need, at most (1.0, 1.0).

    This looks at 30 of the images at most. The sizes in the JSON files are of no use here:
    they describe the page area within the image.
    """
    shapes = []
    for page in pages[::max(1, math.ceil(len(pages) / 30))]:
        try:
            with Image.open(page.path) as img:
                shapes.append((img.width / max(img.size), img.height / max(img.size)))
        except Exception:
            pass  # shown as unreadable in the grid
    return (max(w for w, h in shapes), max(h for w, h in shapes)) if shapes else (1.0, 1.0)


def filter_pages(pages, sel_tools, sel_orients, sel_colors, no_words, min_score=0.0, min_size=0.0):
    """Return the matching pages, each with only its matching words.

    min_size is relative to the area of the typical (median) word of the same page. This makes
    pages comparable whatever their resolution and size, and a single huge word has no influence.
    """
    results = []
    for page in pages:
        # 1) confidence threshold
        words = [w for w in page.words if w.score >= min_score]

        # 2) no-text pages, or pages with at least one word
        if no_words == bool(words):
            continue

        if words:
            # 3) word size, based on all words of the page
            if min_size > 0:
                limit = min_size * statistics.median(w.area for w in words)
                words = [w for w in words if w.area >= limit]

            # 4) property filters
            if sel_tools:
                words = [w for w in words if w.tool in sel_tools]
            if sel_orients:
                words = [w for w in words if w.orient in sel_orients]
            if sel_colors:
                words = [w for w in words
                         if rgb_to_label(parse_color(w.color_code or '0-0-0')) in sel_colors]

            if not words:
                continue

        results.append(page._replace(words=words))
    return results


def scan_folder(job, json_folder):
    """Background task: find the properties available in a JSON folder."""
    pages, problems = load_notebooks(json_folder, job)
    return (*gather_properties(pages), problems, len(pages))


def filter_and_collect(job, json_folder, img_root, vals):
    """Background task: find all pages that match the selection in the window."""
    pages, problems = load_notebooks(json_folder, job)
    matches = filter_pages(
        pages, vals['-TOOLS-'], vals['-ORIENTS-'], vals['-COLORS-'], vals['-NO_WORDS-'],
        float(vals['-MIN_SCORE-']), float(vals['-MIN_AREA-']))

    found, missing, folders = [], [], {}
    for page in matches:
        folder = os.path.join(img_root, page.notebook)
        if folder not in folders:
            folders[folder] = list_files(folder)
        path = find_image_file(folder, folders[folder], page.name)
        if path:
            found.append(page._replace(path=path))
        else:
            missing.append(page)
    return FilterResult(found, len(pages), missing, problems, *gather_properties(pages), thumbnail_shape(found))


# ---- Output names ----
def build_filter_subdir(vals):
    """Return a folder name representing the filter selection.

    Parameters
    ----------
    vals : dict
        Dictionary of GUI values.

    Returns
    -------
    str
        A string encoding the selected filters, thresholds, overlay flag,
        and today's date.
    """
    parts = []
    if vals['-NO_WORDS-']:
        parts.append('no-text')
    else:
        colors = sorted(vals['-COLORS-'], key=COLOR_LABELS.index)
        for selection in (vals['-TOOLS-'], vals['-ORIENTS-'], colors):
            if selection:
                parts.append('_'.join(selection))
        # characters that Windows does not allow in folder names
        parts = [re.sub(r'[<>:"/\\|?*\x00-\x1f]', '-', '_'.join(parts))[:150]] if parts else []
    parts.append(f"conf-{vals['-MIN_SCORE-']}")
    parts.append(f"size-{vals['-MIN_AREA-']}")
    # overlay only makes sense if there are words
    if vals['-OVERLAY-'] and not vals['-NO_WORDS-']:
        parts.append('pred')
    parts.append(datetime.now().strftime('%d.%m.%Y'))
    return '_'.join(parts)


def output_names(pages):
    """Return one file name per page.

    Pages keep the name of their image. Only if the same name occurs more than once
    is the notebook added in front, so that no page overwrites another.
    """
    names = [os.path.basename(page.path) for page in pages]
    count = {}
    for name in names:
        count[name.lower()] = count.get(name.lower(), 0) + 1

    used = {name for name, n in count.items() if n == 1}
    result = []
    for page, name in zip(pages, names):
        if count[name.lower()] > 1:
            stem, ext = os.path.splitext(f'{page.notebook}_{name}')
            name, n = stem + ext, 2
            while name.lower() in used:
                name, n = f'{stem}_{n}{ext}', n + 1
            used.add(name.lower())
        result.append(name)
    return result


# ---- Images ----
def to_rgb(img):
    if img.mode.startswith('I'):  # 16-bit greyscale: scale to 8 bit, convert() would clip it
        img = img.convert('I').point(lambda v: v * (1 / 256)).convert('L')
    return img.convert('RGB')  # always a new image, without the tags that belong to a TIFF file


def word_polygons(word):
    """Yield the outlines of a word as flat coordinate lists [x1, y1, x2, y2, ...]."""
    segments = word.segmentation if isinstance(word.segmentation, list) else []
    if segments and isinstance(segments[0], (int, float)):
        segments = [segments]
    for seg in segments:
        if isinstance(seg, (list, array)) and len(seg) >= 2:
            yield seg


def label_font(size):
    try:
        return ImageFont.load_default(size)
    except TypeError:  # Pillow before 10.1
        return ImageFont.load_default()


def draw_words(img, words, scale=(1.0, 1.0), offset=(0, 0), width=5, font=None, label_height=10):
    """Draw word outlines, and their writing tools if a font is given, onto an RGB image.

    offset is the position of the image within the page, if it shows only a part of it.
    """
    draw = ImageDraw.Draw(img)
    for word in words:
        color = parse_color(word.color_code or '255-255-0')
        for seg in word_polygons(word):
            try:
                pts = [(int(seg[i] * scale[0] - offset[0]), int(seg[i + 1] * scale[1] - offset[1]))
                       for i in range(0, len(seg) - 1, 2)]
            except (TypeError, ValueError, OverflowError):
                continue  # not a list of numbers
            draw.line(pts + [pts[0]], width=width, fill=color)
            if font and word.tool:
                x, y = pts[0]
                draw.text((x, max(y - label_height, round(-offset[1]))), word.tool.upper(), font=font, fill=color)


def replace_file(src, dst):
    """Move src to dst, even if dst exists and is write-protected."""
    if os.path.exists(dst):
        os.chmod(dst, stat.S_IREAD | stat.S_IWRITE)
    for attempt in range(5):
        try:
            return os.replace(src, dst)
        except PermissionError:  # on Windows, a virus scanner may hold a new file for a moment
            if attempt == 4:
                raise
            time.sleep(0.2)


def save_page(page, dst, overlay, cfg):
    """Copy a page image to dst, with its words drawn onto it if overlay is set."""
    partial = f'{dst}.part'  # so that an interrupted save leaves no incomplete image
    try:
        if overlay and page.words:
            draw_overlay_and_save(page, dst, partial, cfg)
        else:
            shutil.copy2(page.path, partial)
        replace_file(partial, dst)
    finally:
        if os.path.exists(partial):
            try:
                os.chmod(partial, stat.S_IREAD | stat.S_IWRITE)
                os.remove(partial)
            except OSError:
                pass  # report the original problem instead


def draw_overlay_and_save(page, dst, partial, cfg):
    """Write an annotated copy of the page in the format given by dst to the file partial."""
    file_format = Image.registered_extensions()[os.path.splitext(dst)[1].lower()]
    with Image.open(page.path) as src:
        # keep resolution, colour profile and, for JPEG, the compression of the original
        options = {key: src.info[key] for key in ('dpi', 'exif') if src.info.get(key)}
        options['icc_profile'] = src.info.get('icc_profile') if src.mode in ('RGB', 'RGBA', 'P') else None
        if file_format == 'JPEG':
            tables = getattr(src, 'quantization', None)
            if tables:
                options['qtables'] = tables
                sampling = JpegImagePlugin.get_sampling(src)
                if sampling != -1:
                    options['subsampling'] = sampling
            else:
                options['quality'] = 95
            if len(options.get('exif', b'')) > 65533:  # more than Pillow can write
                del options['exif']
        elif file_format == 'WEBP' or src.info.get('compression') == 'jpeg':
            options['quality'] = 95
        elif file_format == 'TIFF' and src.mode == '1':
            options['compression'] = 'tiff_lzw'  # fax compression cannot hold colours
        img = to_rgb(src)
        size = max(10, round(max(img.size) / 90))  # so that labels stay readable on large scans
        font = label_font(size) if cfg['show_tool_labels'] else None
        draw_words(img, page.words, font=font, label_height=size + 2)
        img.save(partial, format=file_format, **options)


def load_reduced(path, box, cache=None):
    """Return the image as RGB, reduced to fit into box x box pixels.

    With a cache folder, the reduced image is stored there and reused as long as
    the original does not change.
    """
    stored = None
    if cache:
        info = os.stat(path)
        key = f'{os.path.abspath(path)}|{info.st_mtime_ns}|{info.st_size}|{box}'
        stored = os.path.join(cache, 'pages', hashlib.sha1(key.encode('utf-8', 'replace')).hexdigest() + '.jpg')
        try:
            with Image.open(stored) as img:
                return img.convert('RGB')
        except (OSError, SyntaxError):
            pass  # not cached yet, or damaged

    with Image.open(path) as src:
        img = src if src.mode in ('RGB', 'L') else to_rgb(src)
        img.thumbnail((box, box))  # lets the JPEG decoder skip detail that is not needed
        img = img.convert('RGB')

    if stored:
        partial = f'{stored}.{threading.get_ident()}.part'
        try:
            os.makedirs(os.path.dirname(stored), exist_ok=True)
            img.save(partial, format='JPEG', quality=85)
            os.replace(partial, stored)
        except OSError:
            pass  # the cache is optional
    return img


def make_thumbnail(page, box, overlay=False, cache=None):
    """Return a thumbnail of the page that fits into box, given as (width, height)."""
    # draw on an image twice as large, so that thin outlines stay visible but do not cover the page
    img = load_reduced(page.path, max(box) * 2, cache)
    if overlay and page.words:
        with Image.open(page.path) as src:
            full_size = src.size
        scale = img.width / full_size[0], img.height / full_size[1]
        draw_words(img, page.words, scale, width=2 if len(page.words) <= 60 else 1)
    img.thumbnail(box)
    return img


# ---- Background work ----
class Job(threading.Thread):
    """Runs task(job, *args) in the background and reports to the main loop through a queue."""

    def __init__(self, kind, task, *args):
        super().__init__(daemon=True)
        self.kind = kind
        self.task = task
        self.args = args
        self.messages = queue.Queue()
        self.cancelled = threading.Event()
        self.start()

    def run(self):
        try:
            self.messages.put(('DONE', self.task(self, *self.args)))
        except Exception as err:
            self.messages.put(('ERROR', f'{type(err).__name__}: {err}'))

    def progress(self, current, total):
        self.messages.put(('PROGRESS', current, total))


SAVE_THREADS = 2  # more threads gain little and need much memory for large scans


def save_pages(job, pages, out_dir, overlay, cfg):
    """Background task: save all pages. Returns the number saved and a list of failures."""
    os.makedirs(out_dir, exist_ok=True)
    job.progress(0, len(pages))
    with ThreadPoolExecutor(SAVE_THREADS) as pool:
        tasks = {
            pool.submit(save_page, page, os.path.join(out_dir, name), overlay, cfg): page
            for page, name in zip(pages, output_names(pages))
        }
        for i, _ in enumerate(as_completed(tasks), start=1):
            job.progress(i, len(pages))
            if job.cancelled.is_set():
                pool.shutdown(cancel_futures=True)
                break

    saved, failures = 0, []
    for task, page in tasks.items():
        if task.cancelled():
            continue
        err = task.exception()
        if err:
            # the full text of a file error contains long paths
            reason = getattr(err, 'strerror', None) or f'{type(err).__name__}: {err}'
            failures.append(f'{page.notebook}/{page.name}: {reason}')
        else:
            saved += 1
    return saved, failures
# ---- Look of the controls ----
FONT = ('Segoe UI', 10) if sys.platform == 'win32' else sg.DEFAULT_FONT


def blend(color, other, amount):
    """Mix two (red, green, blue) colours; an amount of 0 gives the first and 1 the other."""
    return tuple(round(a + (b - a) * amount) for a, b in zip(color, other))


def rounded_box(width, height, radius, fill, background, outline=None, line=0):
    """Image of a box with smooth, rounded corners: drawn four times as large, then reduced."""
    image = Image.new('RGB', (4 * width, 4 * height), background)
    ImageDraw.Draw(image).rounded_rectangle((0, 0, 4 * width - 1, 4 * height - 1), 4 * radius, fill, outline, 4 * line)
    return image.resize((width, height), Image.BOX)


class RoundedLook:
    """Rounded controls in the colours of the theme.

    The library still creates the controls and reads their values. Only their drawing changes.
    """
    shared = None  # the styles are the same for all windows

    @classmethod
    def apply_to(cls, window):
        if cls.shared is None:
            cls.shared = cls(window.TKroot)
        look = cls.shared
        for element in window.key_dict.values():
            if isinstance(element, sg.Button):
                element.Widget.configure(style='Rounded.TButton')
            elif isinstance(element, sg.Input):
                look._round_input(element.Widget)
            elif isinstance(element, sg.Listbox):
                look._round_list(element.Widget, element.vsb)
            elif isinstance(element, sg.Checkbox):
                look._round_checkbox(element.Widget)
            elif isinstance(element, sg.Slider):
                RoundedSlider(element.Widget, element.TKIntVar, look)

    def __init__(self, root):
        def rgb(color, default):
            try:
                return tuple(value >> 8 for value in root.winfo_rgb(color))
            except tk.TclError:  # the theme leaves this colour to the system
                return default

        self.root = root
        self.scale = display_scale(root)
        self.back = rgb(root.cget('background'), (240, 240, 240))
        self.text = rgb(sg.theme_text_color(), (0, 0, 0))
        self.button_text = rgb(sg.theme_button_color()[0], (255, 255, 255))
        self.button = rgb(sg.theme_button_color()[1], (40, 59, 91))
        self.field = rgb(sg.theme_input_background_color(), (255, 255, 255))
        self.hover = tuple(min(255, round(1.3 * value) + 6) for value in self.button)
        self.track = blend(self.back, self.field, 0.35)
        self.placeholder = blend(self.back, self.field, 0.12)
        self.images = []  # Tk shows an image only as long as it is referenced here
        self._create_styles(ttk.Style(root))

    def px(self, size):
        """Pixels on the screen for a size at 100 % display scaling."""
        return max(1, round(size * self.scale))

    def photo(self, image):
        self.images.append(ImageTk.PhotoImage(image, master=self.root))
        return self.images[-1]

    def _create_styles(self, style):
        px, white, black = self.px, (255, 255, 255), (0, 0, 0)

        # Tk fills a control with copies of the middle of its image, and Windows is slow at that.
        # The images are therefore about as large as the controls, so that one copy is enough.
        def box(width, height, fill, outline=None):
            return self.photo(rounded_box(width, height, px(6), fill, self.back, outline, px(1.5) if outline else 0))

        def element(name, *images, **options):
            style.element_create(name, 'image', *images, padding=0, **options)

        # buttons
        size = px(160), tkfont.Font(root=self.root, font=FONT).metrics('linespace') + 2 * px(3)
        element('Rounded.button', box(*size, self.button),
                ('disabled', box(*size, blend(self.button, self.back, 0.7))),
                ('pressed', box(*size, blend(self.button, black, 0.3))),
                ('active', 'focus', box(*size, self.hover, self.button_text)), ('active', box(*size, self.hover)),
                ('focus', box(*size, self.button, self.button_text)),
                border=(px(7), 0), width=px(20), sticky='we')
        style.layout('Rounded.TButton', [('Rounded.button', {'sticky': 'nswe', 'children': [
            ('Button.padding', {'sticky': 'nswe', 'children': [('Button.label', {'sticky': 'nswe'})]})]})])
        text = hex_color(self.button_text)
        style.configure('Rounded.TButton', background=hex_color(self.back), foreground=text, anchor='center',
                        padding=(px(11), px(3)), width=0, font=FONT)
        style.map('Rounded.TButton', background=[], foreground=[
            ('disabled', hex_color(blend(self.button_text, self.back, 0.5)))])

        # frame around input fields and lists
        size = px(800), px(140)
        element('Rounded.field', box(*size, self.field), ('focus', box(*size, self.field, self.button)),
                border=px(7), width=px(20), height=px(20), sticky='nswe')
        style.layout('Rounded.TFrame', [('Rounded.field', {'sticky': 'nswe'})])
        style.configure('Rounded.TFrame', background=hex_color(self.back))

        # scrollbars, on the background of the window and of a list
        for name, back in (('Rounded', self.back), ('List', self.field)):
            thumb = blend(back, self.button if back == self.field else self.field, 0.45)

            def bar(fill):
                image = Image.new('RGB', (px(12), px(800)), back)
                image.paste(rounded_box(px(8), px(800) - 2 * px(2), px(4), fill, back), (px(2), px(2)))
                return self.photo(image)

            element(f'{name}.Vertical.Scrollbar.trough', bar(back), height=1, sticky='nswe')
            element(f'{name}.Vertical.Scrollbar.thumb', bar(thumb),
                    ('disabled', bar(back)),  # everything is visible
                    ('pressed', bar(blend(thumb, black, 0.15))), ('hover', bar(blend(thumb, white, 0.25))),
                    border=(0, px(8)), height=px(24), sticky='nswe')
            style.layout(f'{name}.Vertical.TScrollbar', [
                (f'{name}.Vertical.Scrollbar.trough', {'sticky': 'nswe', 'children': [
                    (f'{name}.Vertical.Scrollbar.thumb', {'expand': True, 'sticky': 'nswe'})]})])

        # checkboxes; the image includes the distance to the text
        size, k = px(17), 4
        self.checks = []
        for fill, mark in ((self.field, None), (self.button, self.button_text)):
            image = rounded_box(k * size, k * size, k * px(4), fill, self.back)
            if mark:
                points = [(round(x * k * size), round(y * k * size))
                          for x, y in ((0.25, 0.52), (0.43, 0.7), (0.76, 0.31))]
                ImageDraw.Draw(image).line(points, mark, round(k * 2 * self.scale), joint='curve')
            with_gap = Image.new('RGB', (size + px(6), size), self.back)
            with_gap.paste(image.resize((size, size), Image.BOX), (0, 0))
            self.checks.append(self.photo(with_gap))

    def _frame_around(self, widget, padding):
        """Put a rounded frame in the place of a widget, and the widget into it."""
        frame = ttk.Frame(widget.master, style='Rounded.TFrame', padding=padding)
        place = {k: v for k, v in widget.pack_info().items() if k != 'in'}
        frame.pack(before=widget, **place)
        frame.lower()  # behind the widget; this also keeps the order of the Tab key
        widget.configure(borderwidth=0, highlightthickness=0)
        widget.bind('<FocusIn>', lambda e: frame.state(['focus']), add='+')
        widget.bind('<FocusOut>', lambda e: frame.state(['!focus']), add='+')
        return frame

    def _round_input(self, entry):
        frame = self._frame_around(entry, (self.px(7), self.px(3)))
        entry.pack(in_=frame, fill='x', expand=True, padx=0, pady=0)

    def _round_list(self, listbox, scrollbar):
        frame = self._frame_around(listbox, (self.px(6), self.px(2), self.px(2), self.px(2)))
        listbox.configure(activestyle='none', selectbackground=hex_color(self.button),
                          selectforeground=hex_color(self.button_text), selectborderwidth=0)
        scrollbar.configure(style='List.Vertical.TScrollbar')
        scrollbar.pack(in_=frame, side='right', fill='y')
        listbox.pack(in_=frame, side='left', fill='both', expand=True)

    def _round_checkbox(self, check):
        off, on = self.checks
        back = hex_color(self.back)
        check.configure(indicatoron=False, image=off, selectimage=on, compound='left', borderwidth=0, relief='flat',
                        offrelief='flat', overrelief='flat', selectcolor=back, activebackground=back)


class RoundedSlider(tk.Canvas):
    """A slider with a round handle, shown in the place of a tk.Scale.

    The tk.Scale is hidden, but still holds the value and rounds it to the steps.
    """

    def __init__(self, scale, variable, look):
        self.scale, self.look = scale, look
        self.radius = look.px(8)
        self.text_height = tkfont.Font(root=scale, font=scale.cget('font')).metrics('linespace')
        super().__init__(scale.master, width=scale.winfo_reqwidth(), height=self.text_height + 2 * self.radius + 1,
                         background=scale.cget('background'), highlightthickness=0, takefocus=True)
        self.start, self.end = float(scale.cget('from')), float(scale.cget('to'))
        self.step = float(scale.cget('resolution'))
        self.grip = None  # distance between the mouse and the middle of the handle while dragging
        self.hover = False
        self.photo = self._redraw = None

        place = {k: v for k, v in scale.pack_info().items() if k != 'in'}
        self.pack(before=scale, **place)
        tk.Misc.lower(self, scale)  # keeps the order of the Tab key
        scale.pack_forget()

        variable.trace_add('write', lambda *_: self.draw_soon())
        self.bind('<Configure>', lambda e: self.draw_soon())
        self.bind('<Button-1>', self._on_press)
        self.bind('<B1-Motion>', self._on_drag)
        self.bind('<ButtonRelease-1>', self._on_release)
        for event, hover in (('<Enter>', True), ('<Leave>', False)):
            self.bind(event, lambda e, hover=hover: self._set_hover(hover))
        for event in ('<FocusIn>', '<FocusOut>'):
            self.bind(event, lambda e: self.draw_soon())
        for key, steps in (('<Left>', -1), ('<Down>', -1), ('<Right>', 1), ('<Up>', 1)):
            self.bind(key, lambda e, steps=steps: scale.set(float(scale.get()) + steps * self.step))
        self.bind('<Home>', lambda e: scale.set(self.start))
        self.bind('<End>', lambda e: scale.set(self.end))

    def handle_x(self):
        """Position of the handle for the current value."""
        part = (float(self.scale.get()) - self.start) / (self.end - self.start)
        return self.radius + part * (self.winfo_width() - 1 - 2 * self.radius)

    def _on_press(self, event):
        self.focus_set()
        distance = event.x - self.handle_x()
        self.grip = distance if abs(distance) <= self.radius else 0
        self._on_drag(event)

    def _on_drag(self, event):
        if self.grip is not None:
            part = (event.x - self.grip - self.radius) / max(1, self.winfo_width() - 1 - 2 * self.radius)
            self.scale.set(self.start + min(max(part, 0), 1) * (self.end - self.start))
            self.draw_soon()

    def _on_release(self, _event):
        self.grip = None
        self.draw_soon()

    def _set_hover(self, hover):
        self.hover = hover
        self.draw_soon()

    def draw_soon(self):
        if self._redraw is None:
            self._redraw = self.after_idle(self.draw)

    def draw(self):
        self._redraw = None
        look, r, k = self.look, self.radius, 4  # drawn four times as large, then reduced
        width, x, half = self.winfo_width(), self.handle_x(), look.px(5) / 2
        image = Image.new('RGB', (k * width, k * (2 * r + 1)), look.back)
        pen = ImageDraw.Draw(image)
        top, bottom = r + 0.5 - half, r + 0.5 + half
        for end, color in ((width - 1 - r + half, look.track), (x, look.button)):
            pen.rounded_rectangle((k * (r - half), k * top, k * end, k * bottom), k * half, color)
        active = self.hover or self.grip is not None
        focus = self.focus_get() is self
        for size, color in ((r, look.button_text if focus else look.button),
                            (r - look.px(1.5), look.hover if active else look.button)):
            pen.ellipse([k * v for v in (x + 0.5 - size, r + 0.5 - size, x + 0.5 + size, r + 0.5 + size)], color)
        self.photo = ImageTk.PhotoImage(image.resize((width, 2 * r + 1), Image.BOX), master=self)
        self.delete('all')
        self.create_image(0, self.text_height, image=self.photo, anchor='nw')
        value = self.tk.call(self.scale, 'get')
        text = self.create_text(x, 0, text=value, anchor='n', font=self.scale.cget('font'), fill=hex_color(look.text))
        left, _, right, _ = self.bbox(text)
        self.move(text, max(0, -left) - max(0, right - width), 0)


class RoundedProgress:
    """A progress bar with round ends, drawn on a canvas."""

    def __init__(self, canvas):
        self.canvas, self.look = canvas, RoundedLook.shared
        self.part = 0.0  # 0 to 1
        self.photo = None
        canvas.configure(width=self.look.px(360), height=self.look.px(10), highlightthickness=0)
        canvas.bind('<Configure>', lambda e: self.draw())

    def set(self, part):
        if part != self.part:
            self.part = part
            self.draw()

    def draw(self):
        look, k = self.look, 4  # drawn four times as large, then reduced
        size = width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        bar = Image.new('RGB', (k * width, k * height), look.track)
        end = round(self.part * k * width)
        if end:
            ImageDraw.Draw(bar).rounded_rectangle((-k * height, 0, end, k * height), k * height / 2, look.button)
        shape = Image.new('L', bar.size)
        ImageDraw.Draw(shape).rounded_rectangle((0, 0, k * width - 1, k * height - 1), k * height / 2, 255)
        image = Image.composite(bar, Image.new('RGB', bar.size, look.back), shape)
        self.photo = ImageTk.PhotoImage(image.resize(size, Image.BOX), master=self.canvas)
        self.canvas.delete('all')
        self.canvas.create_image(0, 0, image=self.photo, anchor='nw')


def hex_color(color):
    return '#%02x%02x%02x' % color


# ---- Thumbnail grid ----
class ThumbnailLoader:
    """Creates thumbnails in background threads, only for the pages that are currently wanted."""

    def __init__(self, threads):
        self.finished = queue.Queue()  # (key, image or None if the file cannot be read)
        self._wanted = []
        self._active = set()
        self._changed = threading.Condition()
        for _ in range(threads):
            threading.Thread(target=self._work, daemon=True).start()

    def request(self, tasks):
        """Replace the list of waiting tasks, each given as (key, function, arguments)."""
        with self._changed:
            self._wanted = [task for task in tasks if task[0] not in self._active]
            self._changed.notify_all()

    def _work(self):
        while True:
            with self._changed:
                while not self._wanted:
                    self._changed.wait()
                key, function, args = self._wanted.pop(0)
                self._active.add(key)
            try:
                image = function(*args)
            except Exception:
                image = None
            self.finished.put((key, image))
            with self._changed:
                self._active.discard(key)


class ThumbnailGrid:
    """Scrollable grid of thumbnails on a canvas.

    Only the visible rows exist as canvas items, so the size of the result does
    not matter. The number of columns follows the width of the window.
    """
    GAP = 4
    PHOTO_MEMORY = 128_000_000  # bytes of thumbnails kept for scrolling back

    def __init__(self, canvas, ui_scale, on_open, on_hover):
        self.canvas = canvas
        self.ui_scale = ui_scale
        self.on_open = on_open
        self.on_hover = on_hover

        self.pages = []
        self.shape = 1.0, 1.0  # largest width and height of the thumbnails, relative to their size
        self.thumb_size = 128  # value of the slider
        self.overlay = False
        self.cache = None
        self.size = 128  # thumbnail size on the screen
        self.cell = (128, 128)
        self.columns = 1
        self.height = 1  # of all rows together
        self.anchor = 0  # page that stays in view when the window is resized
        self.selected = None
        self.accept_clicks = True

        self.photos = OrderedDict()  # page index -> PhotoImage, or None if unreadable
        self.items = {}  # page index -> canvas items
        self.version = 0  # increased whenever existing thumbnails become outdated
        self.loader = ThumbnailLoader(min(4, os.cpu_count() or 1))
        self._redraw = None

        self.scrollbar = ttk.Scrollbar(canvas.master, orient='vertical', command=canvas.yview,
                                       style='Rounded.Vertical.TScrollbar')
        self.scrollbar.pack(side='right', fill='y', before=canvas)

        canvas.configure(yscrollincrement=1, highlightthickness=0, yscrollcommand=self._on_scroll)
        canvas.bind('<Configure>', lambda e: self.layout())
        canvas.bind('<Button-1>', self._on_click)
        canvas.bind('<Motion>', lambda e: self.on_hover(self.index_at(e.x, e.y)))
        canvas.bind('<Leave>', lambda e: self.on_hover(None))
        canvas.bind('<MouseWheel>', lambda e: self.scroll_rows(-e.delta / 120))
        canvas.bind('<Button-4>', lambda e: self.scroll_rows(-1))  # mouse wheel on Linux
        canvas.bind('<Button-5>', lambda e: self.scroll_rows(1))
        canvas.bind('<Up>', lambda e: self.scroll_rows(-1))
        canvas.bind('<Down>', lambda e: self.scroll_rows(1))
        canvas.bind('<Prior>', lambda e: canvas.yview_scroll(-1, 'pages'))
        canvas.bind('<Next>', lambda e: canvas.yview_scroll(1, 'pages'))
        canvas.bind('<Home>', lambda e: canvas.yview_moveto(0))
        canvas.bind('<End>', lambda e: canvas.yview_moveto(1))
        self._timer = canvas.after(50, self._collect)

    # -- content --
    def show(self, pages, shape):
        """Show a new list of pages, starting at the top."""
        self.pages = pages
        self.shape = shape
        self.selected = None
        self.anchor = 0
        self._reset()
        self.layout()

    def configure(self, thumb_size, overlay, cache):
        """Apply display settings; the page in view stays in view."""
        if (thumb_size, overlay, cache) == (self.thumb_size, self.overlay, self.cache):
            return
        self.thumb_size, self.overlay, self.cache = thumb_size, overlay, cache
        self._reset()
        self.layout()

    def select(self, index):
        """Mark a page and make sure that it is visible."""
        self.selected = index
        row = index // self.columns * self.cell[1]
        top, height = self.canvas.canvasy(0), self.canvas.winfo_height()
        if row < top or row + self.cell[1] > top + height:
            self.canvas.yview_moveto(row / self.height)
        self._clear_items()
        self.draw_soon()

    def close(self):
        self.canvas.after_cancel(self._timer)
        self.loader.request([])

    def _reset(self):
        self.version += 1
        self.photos.clear()
        self.size = round(self.thumb_size * self.ui_scale)
        width, height = self.shape  # avoids gaps between narrow pages
        self.cell = math.ceil(self.size * width) + self.GAP, math.ceil(self.size * height) + self.GAP

    # -- geometry --
    def layout(self):
        """Arrange the columns for the current width, keeping the anchor page in the top row."""
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        self.columns = max(1, width // self.cell[0])
        rows = math.ceil(len(self.pages) / self.columns)
        self.height = max(height, rows * self.cell[1])
        self._clear_items()
        self.canvas.configure(scrollregion=(0, 0, width, self.height))
        self.canvas.yview_moveto(self.anchor // self.columns * self.cell[1] / self.height)
        self.draw_soon()

    def scroll_rows(self, rows):
        self.canvas.yview_scroll(round(rows * self.cell[1] / 2), 'units')

    def index_at(self, x, y):
        """Page index at a window position, or None."""
        column = int(x * self.columns / max(1, self.canvas.winfo_width()))
        index = int(self.canvas.canvasy(y) // self.cell[1]) * self.columns + column
        return index if 0 <= index < len(self.pages) and column < self.columns else None

    # -- events --
    def _on_scroll(self, first, last):
        self.scrollbar.set(first, last)
        self.draw_soon()

    def _on_click(self, event):
        self.canvas.focus_set()
        index = self.index_at(event.x, event.y)
        if index is not None and self.accept_clicks:
            self.accept_clicks = False  # until the preview is closed; ignores double clicks
            self.on_open(self.pages, index)

    # -- drawing --
    def draw_soon(self):
        if self._redraw is None:
            self._redraw = self.canvas.after_idle(self._draw)

    def _clear_items(self):
        self.canvas.delete('all')
        self.items.clear()

    def _draw(self):
        self._redraw = None
        top, height = self.canvas.canvasy(0), self.canvas.winfo_height()
        first = max(0, int(top // self.cell[1]) * self.columns)
        last = min(len(self.pages), (int((top + height) // self.cell[1]) + 1) * self.columns)
        if not first <= self.anchor < first + self.columns:
            self.anchor = first
        for index in [i for i in self.items if not first <= i < last]:
            self.canvas.delete(*self.items.pop(index))
        for index in range(first, last):
            if index not in self.items:
                self._draw_cell(index)

        # scrolling moves another page under the mouse
        x, y = self.canvas.winfo_pointerxy()
        if self.canvas.winfo_containing(x, y) is self.canvas:
            self.on_hover(self.index_at(x - self.canvas.winfo_rootx(), y - self.canvas.winfo_rooty()))

        # load the visible rows first, then one screen below and above
        screen = last - first
        order = [*range(first, last), *range(last, min(len(self.pages), last + screen)),
                 *range(max(0, first - screen), first)]
        box = self.cell[0] - self.GAP, self.cell[1] - self.GAP
        self.loader.request([
            ((self.version, i), make_thumbnail, (self.pages[i], box, self.overlay, self.cache))
            for i in order if i not in self.photos])

        limit = max(4 * screen, self.PHOTO_MEMORY // (4 * self.size ** 2))
        while len(self.photos) > limit:
            self.photos.popitem(last=False)

    def _draw_cell(self, index):
        row, column = divmod(index, self.columns)
        pitch = self.canvas.winfo_width() / self.columns
        x, y = (column + 0.5) * pitch, (row + 0.5) * self.cell[1]
        w, h = (self.cell[0] - self.GAP) / 2, (self.cell[1] - self.GAP) / 2
        photo = self.photos.get(index)
        items = []
        if photo:
            self.photos.move_to_end(index)
            w, h = photo.width() / 2, photo.height() / 2
            items.append(self.canvas.create_image(x, y, image=photo))
        else:
            text = 'Cannot open\n' + self.pages[index].name if index in self.photos else ''
            color = hex_color(RoundedLook.shared.placeholder)
            items.append(self.canvas.create_rectangle(x - w, y - h, x + w, y + h, fill=color, width=0))
            items.append(self.canvas.create_text(x, y, text=text, fill=hex_color(RoundedLook.shared.text), width=2 * w,
                                                 justify='center'))
        if index == self.selected:
            items.append(self.canvas.create_rectangle(x - w, y - h, x + w, y + h, outline='#ffb000', width=3))
        self.items[index] = items

    def _collect(self):
        """Take finished thumbnails from the loader, for at most 15 ms at a time."""
        deadline = time.perf_counter() + 0.015
        try:
            while time.perf_counter() < deadline:
                (version, index), image = self.loader.finished.get_nowait()
                if version != self.version:
                    continue
                self.photos[index] = ImageTk.PhotoImage(image, master=self.canvas) if image else None
                if index in self.items:
                    self.canvas.delete(*self.items.pop(index))
                    self._draw_cell(index)
        except queue.Empty:
            pass
        self._timer = self.canvas.after(30, self._collect)


# ---- Preview ----
class PreviewCanvas:
    """Shows one page fitted to the window, with zooming and moving."""

    def __init__(self, canvas, ui_scale):
        self.canvas = canvas
        self.font_size = round(12 * ui_scale)
        self.page = self.image = self.photo = None
        self.message = ''
        self.zoom = 1.0  # 1 = whole page visible
        self.center = 0.5, 0.5  # part of the page in the middle of the window
        self.drag = None
        self._redraw = None

        canvas.bind('<Configure>', lambda e: self.draw_soon())
        canvas.bind('<MouseWheel>', lambda e: self.zoom_at(e.x, e.y, 1.25 ** (e.delta / 120)))
        canvas.bind('<Button-4>', lambda e: self.zoom_at(e.x, e.y, 1.25))
        canvas.bind('<Button-5>', lambda e: self.zoom_at(e.x, e.y, 1 / 1.25))
        canvas.bind('<Button-1>', lambda e: setattr(self, 'drag', (e.x, e.y)))
        canvas.bind('<B1-Motion>', self._on_drag)
        canvas.bind('<Double-Button-1>', lambda e: self.fit())

    def show(self, page, overlay, show_labels):
        self.page, self.overlay, self.show_labels = page, overlay, show_labels
        try:
            with Image.open(page.path) as src:
                self.image = to_rgb(src)
        except Exception as err:
            self.image = None
            self.message = f'This image cannot be opened.\n{type(err).__name__}: {err}'
        self.fit()

    def fit(self):
        self.zoom, self.center = 1.0, (0.5, 0.5)
        self.draw_soon()

    def scale(self):
        """Screen pixels per image pixel."""
        fit = min(self.canvas.winfo_width() / self.image.width, self.canvas.winfo_height() / self.image.height, 1.0)
        return fit * self.zoom

    def zoom_at(self, x, y, factor):
        """Zoom while keeping the point under the mouse in place."""
        if not self.image:
            return
        dx, dy = x - self.canvas.winfo_width() / 2, y - self.canvas.winfo_height() / 2
        before = self.scale()
        # up to four screen pixels per image pixel
        self.zoom = min(max(self.zoom * factor, 1.0), max(1.0, 4 * self.zoom / before))
        shift = 1 / before - 1 / self.scale()
        self.center = (self.center[0] + dx * shift / self.image.width,
                       self.center[1] + dy * shift / self.image.height)
        self.draw_soon()

    def _on_drag(self, event):
        if not self.image or not self.drag:
            return
        scale = self.scale()
        self.center = (self.center[0] - (event.x - self.drag[0]) / scale / self.image.width,
                       self.center[1] - (event.y - self.drag[1]) / scale / self.image.height)
        self.drag = event.x, event.y
        self.draw_soon()

    def draw_soon(self):
        if self._redraw is None:
            self._redraw = self.canvas.after_idle(self.draw)

    def draw(self):
        self._redraw = None
        self.canvas.delete('all')
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        if not self.image:
            self.canvas.create_text(width / 2, height / 2, text=self.message, fill=hex_color(RoundedLook.shared.text),
                                    width=width * 0.9, justify='center')
            return

        # visible part of the page, in image pixels
        scale = self.scale()
        box, center = [], []
        for size, view, middle in ((self.image.width, width, self.center[0]),
                                   (self.image.height, height, self.center[1])):
            half = min(view / scale, size) / 2
            middle = min(max(middle * size, half), size - half)
            box.append((middle - half, middle + half))
            center.append(middle / size)
        self.center = tuple(center)
        (left, right), (top, bottom) = box

        shown = self.image.resize(
            (max(1, round((right - left) * scale)), max(1, round((bottom - top) * scale))),
            Image.BICUBIC if scale > 1 else Image.LANCZOS, box=(left, top, right, bottom), reducing_gap=2.0)
        if self.overlay:
            # drawn at screen size, so outlines and labels stay readable on large scans
            draw_words(shown, self.page.words, (scale, scale), (left * scale, top * scale), width=2,
                       font=label_font(self.font_size) if self.show_labels else None,
                       label_height=self.font_size + 2)
        self.photo = ImageTk.PhotoImage(shown, master=self.canvas)
        self.canvas.create_image(width / 2, height / 2, image=self.photo)


# ---- Main GUI ----
FILTER_KEYS = ('-TOOLS-', '-ORIENTS-', '-COLORS-', '-NO_WORDS-', '-MIN_SCORE-', '-MIN_AREA-')

HELP_TEXT = """Usage:
• Pick JSON & image folders. Each JSON file needs a folder with the same name in Images Root.
• Select visual properties. An empty selection means no restriction. Pages without text are only shown with \
'No-text', which ignores the selected properties.
• Filter & Show displays the matching pages as thumbnails.
• Click a thumbnail for a preview. There, use the arrow keys for the next or previous page, the mouse wheel to zoom, \
drag to move, double-click to fit the page and Esc to close.
• Save results copies the pages shown to a new folder in Output Folder, or to 'output' next to ScriptSight if that \
field is empty. With 'Overlay predictions', the matching words are drawn onto the copies.

Text colours are sorted into six groups. Yellow and olive tones count as green, and brown can be red or green."""

ABOUT_TEXT = ('ScriptSight\n'
              'Experimental beta version\n'
              '© 2025 Dr. Hussein Mohammed\n'
              'VMA lab at the CSMC')

HELP_SCORE_TEXT = ('Set the minimum word-detection confidence required for the results to be considered. This number '
                   'represents the model confidence score.')

HELP_AREA_TEXT = ('Set the minimum word size, compared with the typical (median) word on the same page: 0.5 means at '
                  'least half its area, 2 means at least twice its area. Pages without a matching word of this size '
                  'are not shown.\n\nWords are only compared with words on the same page, so the resolution of the '
                  'images and the size of the pages have no influence.')


def enable_dpi_awareness():
    """Let Windows show the window sharp instead of enlarging it on high-resolution screens."""
    if sys.platform == 'win32':
        try:
            ctypes.OleDLL('shcore').SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass


def display_scale(widget):
    """1.0 at 100 % display scaling, 1.5 at 150 %."""
    return max(1.0, round(widget.winfo_fpixels('1i') / 96, 2))


def open_window(title, layout, **options):
    """Create a window with rounded controls. It stays invisible until place_window() is called."""
    window = sg.Window(title, layout, font=FONT, use_ttk_buttons=True, alpha_channel=0, finalize=True, **options)
    RoundedLook.apply_to(window)
    return window


def screen_area(window):
    """Position and size available to a window on the monitor of the given window.

    Returns left, top, width and height, without the taskbar and a title bar.
    """
    root = window.TKroot
    left, top, right, bottom = 0, 0, root.winfo_screenwidth(), root.winfo_screenheight()
    if sys.platform == 'win32':
        user32 = ctypes.WinDLL('user32')
        user32.MonitorFromWindow.restype = ctypes.c_void_p
        monitor = user32.MonitorFromWindow(ctypes.c_void_p(int(root.wm_frame(), 16)), 2)  # 2 = nearest
        info = (ctypes.c_long * 10)(40)  # MONITORINFO: its size, monitor (4 values), work area (4), flags
        if user32.GetMonitorInfoW(ctypes.c_void_p(monitor), info):
            left, top, right, bottom = info[5:9]
    title_bar = round(root.winfo_fpixels('1i') * 0.35)
    return left, top, right - left, bottom - top - title_bar


def place_window(window, width, height, parent=None):
    """Centre a window on the monitor of its parent, make it fit there, and show it."""
    left, top, max_width, max_height = screen_area(parent or window)
    width, height = min(width, max_width), min(height, max_height)
    window.TKroot.geometry(f'{width}x{height}+{left + (max_width - width) // 2}+{top + (max_height - height) // 3}')
    window.TKroot.update()  # paint everything before the window becomes visible
    window.set_alpha(1)


def show_message(title, text, buttons=('OK',), parent=None):
    """Show a message and return the button that was clicked (None if closed otherwise)."""
    layout = [[sg.Text(text, size=(80, None) if len(text) > 80 else (None, None))],
              [sg.Button(b, bind_return_key=(b == buttons[0])) for b in buttons]]
    window = open_window(title, layout, modal=True)
    window.TKroot.update_idletasks()
    place_window(window, window.TKroot.winfo_reqwidth(), window.TKroot.winfo_reqheight(), parent)
    window.bind('<Escape>', '-ESC-')
    window[buttons[0]].Widget.focus_force()  # the button that Enter activates
    event, _ = window.read()
    window.close()
    return event if event in buttons else None


def build_window(cfg):
    def heading(text):
        return [sg.Text(text, font=(FONT[0], 13, 'bold'), pad=((0, 0), (2, 0)))]

    def folder_row(label, value, key):
        return [sg.Text(label, size=(14, 1)), sg.Input(value, key=key, expand_x=True), sg.FolderBrowse(target=key)]

    def property_list(label, key, rows, values=()):
        return [sg.Text(label, size=(18, 1)),
                sg.Listbox(values=list(values), select_mode='multiple', size=(20, rows), key=key),
                sg.Text('', size=(4, 1))]

    def slider(label, value, maximum, step, key, help_key):
        return [sg.Text(label, size=(15, 1)),
                sg.Slider((0.0, maximum), value, resolution=step, orientation='h', size=(20, 15), key=key),
                sg.Button('?', key=help_key, tooltip=f'What does {label} do?')]

    filters = [
        heading('Select Paths'),
        folder_row('JSON Folder:', cfg['json_folder'], '-JSON-'),
        folder_row('Images Root:', cfg['img_folder'], '-IMG-'),
        folder_row('Output Folder:', cfg['out_folder'], '-OUT-'),
        [sg.HorizontalSeparator()],
        heading('Select Properties'),
        property_list('Writing Implement', '-TOOLS-', 3) + [
            sg.Checkbox('No-text', key='-NO_WORDS-', tooltip='Show only pages without text'),
            sg.Checkbox('Overlay predictions', key='-OVERLAY-', tooltip='Draw the matching words onto the pages'),
            sg.Button('Clear selection', tooltip='Reset all properties')],
        property_list('Text Orientation', '-ORIENTS-', 2)
        + slider('Min. confidence', cfg['min_score'], 1.0, 0.05, '-MIN_SCORE-', '-HELP_SCORE-'),
        property_list('Text Colour', '-COLORS-', 6, cfg['basic_colors'])
        + slider('Min. word size', cfg['min_area'], 5.0, 0.1, '-MIN_AREA-', '-HELP_AREA-'),
        [sg.HorizontalSeparator()],
    ]
    layout = [
        [sg.pin(sg.Column(filters, key='-FILTERS-', pad=(0, 0), expand_x=True), expand_x=True)],
        heading('Change Settings'),
        [sg.Checkbox('Enable cache', key='-CACHE-', default=cfg['cache_enabled'],
                     tooltip='Keep thumbnails on disk, so that they load faster next time'),
         sg.Text('Thumb size'),
         sg.Slider((64, 256), cfg['thumb_size'], orientation='h', size=(20, 15), key='-SLIDER-'),
         sg.Button('Filter & Show', bind_return_key=True),
         sg.Button('Save results'),

         # app-level controls, on the right
         sg.Push(),
         sg.Button('Exit'),
         sg.Button('Help'),
         sg.Button('About')],
        [sg.HorizontalSeparator()],
        [sg.Button('Hide filters', key='-TOGGLE-', tooltip='Show or hide the folders and properties'),
         sg.Text('', key='-STATUS-', expand_x=True)],
        [sg.Canvas(key='-THUMB_COL-', size=(800, 100), pad=(0, 0), background_color=sg.theme_background_color(),
                   expand_x=True, expand_y=True)],
        [sg.Canvas(key='-PROG-', size=(1, 1), background_color=sg.theme_background_color()),
         sg.Text('', size=(12, 1), key='-PCT-'),
         sg.Button('Stop', disabled=True, tooltip='Stop filtering or saving'),
         sg.Text('', key='-HOVER-', expand_x=True)],
    ]
    window = open_window('ScriptSight', layout, resizable=True, element_padding=(5, 2))
    for key in ('-STATUS-', '-HOVER-'):
        window[key].Widget.configure(wraplength=0, width=1)  # a long text must not widen the window
    # if the screen is small, shorten the thumbnails and not the row below them
    window['-PROG-'].ParentRowFrame.pack(side='bottom', fill='x', before=window['-THUMB_COL-'].ParentRowFrame)
    return window


class App:
    def __init__(self):
        self.cfg, note = load_config()
        GLOBAL_CFG.update(self.cfg)
        enable_dpi_awareness()
        self.window = build_window(self.cfg)
        self.ui_scale = display_scale(self.window.TKroot)
        self.progress = RoundedProgress(self.window['-PROG-'].Widget)
        self.texts = {}  # latest text of the status fields
        self.grid = ThumbnailGrid(
            self.window['-THUMB_COL-'].Widget, self.ui_scale,
            on_open=lambda pages, index: self.window.write_event_value('-OPEN-', (pages, index)),
            on_hover=self.show_page_name)
        self.fit_to_screen()

        self.vals = {}  # latest values of all controls
        self.job = None
        self.json_folder = ''  # the folder whose properties are listed
        self.typed = (self.cfg['json_folder'], 0.0)  # content of the JSON field and time of its last change
        self.result_vals = None  # control values that produced the pages in the grid
        self.result_text = ''
        self.problems = []  # already reported to the user
        self.preview = None
        self.message_open = False
        self.close_requested = False
        # the library can miss a click on X while it is busy, so handle it here
        self.window.TKroot.protocol('WM_DELETE_WINDOW', self.on_close)

        if note:
            self.message('Settings', note)

    def fit_to_screen(self):
        self.grid.canvas.configure(height=round(100 * self.ui_scale))
        min_width, min_height = self.limit_size()
        width, height = self.cfg['window_size'] or (0, round(900 * self.ui_scale))
        place_window(self.window, max(width, min_width), max(height, min_height))

    def limit_size(self):
        """Do not let the window become smaller than its controls. Returns this size."""
        root = self.window.TKroot
        root.update_idletasks()
        _, _, max_width, max_height = screen_area(self.window)
        width, height = min(root.winfo_reqwidth(), max_width), min(root.winfo_reqheight(), max_height)
        root.minsize(width, height)
        return width, height

    # -- main loop --
    def run(self):
        actions = {
            'Filter & Show': self.start_filter,
            'Save results': self.start_save,
            'Stop': self.stop_job,
            'Clear selection': self.clear_selection,
            '-TOGGLE-': self.toggle_filters,
            'Help': lambda: self.message('Help', HELP_TEXT),
            'About': lambda: self.message('About', ABOUT_TEXT),
            '-HELP_SCORE-': lambda: self.message('Help: Min. confidence', HELP_SCORE_TEXT),
            '-HELP_AREA-': lambda: self.message('Help: Min. word size', HELP_AREA_TEXT),
        }
        while True:
            event, vals = self.window.read(timeout=100)
            if event == sg.WIN_CLOSED:
                break
            self.vals = vals
            if event == '-OPEN-':
                pages, index = vals['-OPEN-']
                if pages is self.grid.pages:  # not replaced by a new result in the meantime
                    self.open_preview(index)
                self.grid.accept_clicks = True
            elif event == 'Exit' or self.close_requested:
                self.close_requested = False
                if self.confirm_exit():
                    break
            elif event in actions and not self.window[event].Disabled:  # a click may arrive late
                actions[event]()
            self.follow_job()
            self.follow_controls()

        self.grid.close()
        if self.vals:
            self.store_settings()
        if self.job:
            self.job.cancelled.set()
            self.job.join(3)  # let a page that is being saved finish
        self.window.close()

    def on_close(self):
        """Called when the X button of the main window is clicked."""
        if not self.message_open:
            self.close_requested = True
            if self.preview:
                self.preview['Close'].click()

    def confirm_exit(self):
        if self.job and self.job.kind == 'save':
            return self.message('Exit', 'Saving is not finished yet. Stop saving and exit?',
                                ('Stop and exit', 'Continue saving')) == 'Stop and exit'
        return True

    def message(self, title, text, buttons=('OK',)):
        self.message_open = True
        try:
            return show_message(title, text, buttons, self.window)
        finally:
            self.message_open = False

    def set_text(self, key, text):
        if self.texts.get(key) != text:
            self.texts[key] = text
            self.window[key].update(text)

    def store_settings(self):
        root = self.window.TKroot
        self.cfg.update({
            'json_folder': clean_path(self.vals['-JSON-']),
            'img_folder': clean_path(self.vals['-IMG-']),
            'out_folder': clean_path(self.vals['-OUT-']),
            'cache_enabled': self.vals['-CACHE-'],
            'thumb_size': int(self.vals['-SLIDER-']),
            'min_score': float(self.vals['-MIN_SCORE-']),
            'min_area': float(self.vals['-MIN_AREA-']),
        })
        if not self.window.is_closed() and root.state() == 'normal':  # not maximised
            self.cfg['window_size'] = [root.winfo_width(), root.winfo_height()]
        save_config(self.cfg)

    # -- controls --
    def follow_controls(self):
        """React to changes of the controls that need no button click."""
        vals = self.vals
        self.grid.configure(int(vals['-SLIDER-']), vals['-OVERLAY-'],
                            cache_folder({**self.cfg, 'cache_enabled': vals['-CACHE-']}))

        # list the properties of a new JSON folder, once typing has paused
        folder = clean_path(vals['-JSON-'])
        if folder != self.typed[0]:
            self.typed = folder, time.monotonic()
        elif (folder != self.json_folder and time.monotonic() - self.typed[1] > 0.5
              and (self.job is None or self.job.kind == 'scan')):
            if folder and os.path.isdir(folder):
                self.start_job('scan', scan_folder, folder)
            self.json_folder = folder

        text = self.result_text
        if self.result_vals and (not self.job or self.job.kind == 'scan') and (
                any(vals[key] != self.result_vals[key] for key in FILTER_KEYS)
                or any(clean_path(vals[key]) != self.result_vals[key] for key in ('-JSON-', '-IMG-'))):
            text = 'Selection changed: click Filter & Show to update  –  ' + text
        self.set_text('-STATUS-', text)

    def clear_selection(self):
        for key in ('-TOOLS-', '-ORIENTS-', '-COLORS-'):
            self.window[key].update(set_to_index=[])
        self.window['-NO_WORDS-'].update(False)
        self.window['-MIN_SCORE-'].update(0.0)
        self.window['-MIN_AREA-'].update(0.0)

    def toggle_filters(self):
        column = self.window['-FILTERS-']
        show = not column.visible
        column.update(visible=show)
        self.window['-TOGGLE-'].update('Hide filters' if show else 'Show filters')
        self.limit_size()

    def update_list(self, key, values):
        """Change the entries of a property list, keeping the selection."""
        element = self.window[key]
        if list(element.get_list_values()) != values:
            selected = element.get()
            element.update(values=values, set_to_index=[i for i, v in enumerate(values) if v in selected])

    def show_page_name(self, index):
        text = ''
        if index is not None:
            page = self.grid.pages[index]
            text = f'{page.name}  –  {page.notebook}'
        self.set_text('-HOVER-', text)

    # -- background jobs --
    def start_job(self, kind, task, *args):
        """Start a job; a job that is still running is abandoned."""
        if self.job:
            self.job.cancelled.set()
            if self.job.kind == 'scan':
                self.json_folder = ''  # list its properties later
        self.job = Job(kind, task, *args)
        self.update_buttons()

    def update_buttons(self):
        kind = self.job.kind if self.job else None
        self.window['Filter & Show'].update(disabled=kind == 'save')
        self.window['Save results'].update(disabled=kind in ('filter', 'save'))
        self.window['Stop'].update(disabled=kind not in ('filter', 'save'))

    def stop_job(self):
        if not self.job:
            return
        self.job.cancelled.set()
        if self.job.kind == 'filter':  # saving still reports what was written
            self.end_job()

    def end_job(self):
        self.job = None
        self.update_buttons()
        self.show_progress(0, 0)

    def show_progress(self, current, total):
        self.progress.set(current / total if total else 0.0)
        self.set_text('-PCT-', f'{current}/{total}' if total else '')

    def follow_job(self):
        """Process the messages of the background job."""
        job, progress = self.job, None
        while job:
            try:
                kind, *content = job.messages.get_nowait()
            except queue.Empty:
                break
            if kind == 'PROGRESS':
                progress = content
                continue
            self.end_job()
            if kind == 'ERROR':
                self.message('Error', content[0])
            else:
                {'scan': self.scan_done, 'filter': self.filter_done, 'save': self.save_done}[job.kind](job, content[0])
            return
        if progress:
            self.show_progress(*progress)

    def report_problems(self, problems):
        if problems and problems != self.problems:
            more = f'\n… and {len(problems) - 10} more' if len(problems) > 10 else ''
            self.message('JSON files', 'Some JSON files have problems:\n\n' + '\n'.join(problems[:10]) + more)
        self.problems = problems

    def scan_done(self, job, result):
        tools, orients, problems, count = result
        self.update_list('-TOOLS-', tools)
        self.update_list('-ORIENTS-', orients)
        if not self.result_vals:
            self.result_text = (f'{count} pages available. Select properties and click Filter & Show.' if count
                                else 'The JSON folder contains no JSON files with pages.')
        self.report_problems(problems)

    # -- filtering --
    def start_filter(self):
        folders = {}
        for key, label in (('-JSON-', 'JSON Folder'), ('-IMG-', 'Images Root')):
            folders[key] = clean_path(self.vals[key])
            if not folders[key]:
                self.message('Error', f'Please choose a folder for "{label}".')
                return
            if not os.path.isdir(folders[key]):
                self.message('Error', f'{label} not found:\n{folders[key]}')
                return
        self.store_settings()
        self.typed = folders['-JSON-'], 0.0
        self.start_job('filter', filter_and_collect, folders['-JSON-'], folders['-IMG-'], {**self.vals, **folders})
        self.grid.canvas.focus_set()  # so that the keys scroll the thumbnails

    def filter_done(self, job, result):
        self.json_folder, img_root, vals = job.args
        found, missing = len(result.pages), len(result.missing)
        self.update_list('-TOOLS-', result.tools)
        self.update_list('-ORIENTS-', result.orients)
        self.result_vals = vals
        self.grid.show(result.pages, result.shape)

        if found or missing:
            self.result_text = f'{found + missing} of {result.total} pages match'
        elif result.total:
            self.result_text = f'No pages match this selection ({result.total} pages searched)'
        else:
            self.result_text = 'The JSON folder contains no JSON files with pages.'
        if missing:
            example = result.missing[0]
            self.result_text += f'; {missing} not shown because their image is missing, e.g. ' \
                                f'{example.name}  –  {example.notebook}'
        self.report_problems(result.problems)
        if missing and not found:
            expected = os.path.join(img_root, example.notebook, example.name)
            self.message('Images not found',
                         f'{missing} pages match, but none of their images was found. Images Root must contain one '
                         f'folder per JSON file, with the same name. For example, this image is missing:\n\n{expected}')

    # -- saving --
    def start_save(self):
        if not self.grid.pages:
            self.message('Save results', 'There are no pages to save. Click Filter & Show, or change the '
                                         'selection if no pages matched.')
            return
        overlay = self.vals['-OVERLAY-']
        # named after the selection that produced the pages, which may have been changed since
        name = build_filter_subdir({**self.result_vals, '-OVERLAY-': overlay})
        folder = clean_path(self.vals['-OUT-'])
        out_dir = os.path.abspath(os.path.join(folder or DATA_DIR / 'output', name))
        try:
            existing = len(os.listdir(out_dir))
        except FileNotFoundError:
            existing = 0
        except OSError as err:
            self.message('Error', f'The output folder cannot be used:\n{err}')
            return
        if existing:
            choice = self.message(
                'Save results', f'This folder already contains {existing} files:\n{out_dir}\n\n'
                'Files with the same name would be replaced, others would be kept.',
                ('New folder', 'Use this folder', 'Cancel'))
            if choice == 'New folder':
                n = 2
                while os.path.exists(f'{out_dir}_{n}'):
                    n += 1
                out_dir = f'{out_dir}_{n}'
            elif choice != 'Use this folder':
                return
        self.store_settings()
        self.start_job('save', save_pages, self.grid.pages, out_dir, overlay, self.cfg.copy())

    def save_done(self, job, result):
        pages, out_dir, *_ = job.args
        saved, failures = result
        text = f'Saved {saved} of {len(pages)} pages to:\n{out_dir}'
        if job.cancelled.is_set():
            text = 'Stopped. ' + text
        if failures:
            more = f'\n… and {len(failures) - 10} more' if len(failures) > 10 else ''
            text += f'\n\n{len(failures)} pages could not be saved:\n' + '\n'.join(failures[:10]) + more
        buttons = ('OK', 'Open folder') if hasattr(os, 'startfile') else ('OK',)
        if self.message('Save results', text, buttons) == 'Open folder':
            try:
                os.startfile(out_dir)
            except OSError as err:
                self.message('Error', f'The folder cannot be opened:\n{err}')

    # -- preview --
    def open_preview(self, index):
        pages = self.grid.pages
        layout = [
            [sg.Canvas(key='-IMAGE-', size=(200, 200), pad=(0, 0), background_color=sg.theme_background_color(),
                       expand_x=True, expand_y=True)],
            [sg.Button('Previous'), sg.Button('Next'), sg.Button('Close'),
             sg.Text('Wheel: zoom   Drag: move   Double-click: fit')]]
        window = open_window('Preview', layout, modal=True, resizable=True)
        for key, event in (('<Left>', 'Previous'), ('<Right>', 'Next'), ('<Escape>', 'Close')):
            window.bind(key, event)
        preview = PreviewCanvas(window['-IMAGE-'].Widget, self.ui_scale)
        root = window.TKroot

        def show_page():
            page = pages[index]
            preview.show(page, self.vals['-OVERLAY-'], self.cfg['show_tool_labels'])
            window.set_title(f'Preview {page.name}  –  {page.notebook}  ({index + 1} of {len(pages)})')
            window['Previous'].update(disabled=index == 0)
            window['Next'].update(disabled=index == len(pages) - 1)
            root.update_idletasks()  # draws the page, even while an arrow key is held down

        show_page()
        smallest = root.winfo_reqwidth(), root.winfo_reqheight()
        controls = smallest[1] - 200  # height of everything below the image
        _, _, max_width, max_height = screen_area(self.window)
        room = max_width * 0.9, max_height - controls
        width, height = preview.image.size if preview.image else (400, 400)
        ratio = min(room[0] / width, room[1] / height, 1.0)
        place_window(window, max(smallest[0], round(width * ratio)), max(200, round(height * ratio)) + controls,
                     self.window)
        root.minsize(*smallest)
        root.focus_force()

        self.preview = window
        while not self.close_requested:
            event, _ = window.read()
            if event == 'Previous' and index > 0:
                index -= 1
                show_page()
            elif event == 'Next' and index < len(pages) - 1:
                index += 1
                show_page()
            elif event not in ('Previous', 'Next'):
                break
        self.preview = None
        preview.image = preview.photo = None  # the library keeps closed windows in memory
        window.close()
        self.grid.select(index)


def main():
    # the catalogues are many small objects; searching them less often for garbage saves loading time
    gc.set_threshold(50_000, 50, 100)
    App().run()


if __name__ == '__main__':
    main()
