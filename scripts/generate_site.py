#!/usr/bin/env python3
import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import UTC, datetime
from email.utils import format_datetime
from html import escape
from pathlib import Path
from urllib.parse import quote
from xml.etree import ElementTree as ET

from PIL import Image

BASE_DIR = os.environ.get('SITE_ROOT') or os.getcwd()
MAJOR_BUILDS_DIR = os.path.join(BASE_DIR, 'major-builds')
QUICK_BUILDS_DIR = os.path.join(BASE_DIR, 'quick-builds')
TEMPLATES_DIR = os.path.join(BASE_DIR, 'templates')
POSTER_WEBP_BUDGET_BYTES = 150 * 1024

_SHA256_CACHE = {}
_VIDEO_META_CACHE = {}
_VIDEO_OPT_CACHE = {}
_IMAGE_AR_CACHE = {}


def atomic_write(filepath, content, mode='w', encoding='utf-8'):
    """Atomically write file via NamedTemporaryFile + os.replace."""
    folder = os.path.dirname(filepath)
    os.makedirs(folder, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode=mode, dir=folder, delete=False, encoding=encoding if 'b' not in mode else None
    ) as temp_file:
        temp_file.write(content)
        temp_path = temp_file.name
    os.replace(temp_path, filepath)


_WHITESPACE_SENSITIVE_BLOCK = re.compile(r'(<(script|style|pre|textarea)\b.*?</\2\s*>)', re.S | re.I)


def compact_html(markup):
    """Drop source indentation outside whitespace-sensitive elements.

    Each newline is kept, so whitespace between inline elements still renders
    as a single space; only the bytes spent on template indentation go away.
    """
    parts = _WHITESPACE_SENSITIVE_BLOCK.split(markup)
    # re.split with two groups yields: text, block, tag-name, text, block, tag-name, ...
    out = []
    for index, part in enumerate(parts):
        kind = index % 3
        if kind == 0:
            out.append(re.sub(r'\n[ \t]+', '\n', part))
        elif kind == 1:
            out.append(part)
    return ''.join(out)


def set_base_dir(base):
    """Update global directory paths when targeting an isolated output root."""
    global BASE_DIR, MAJOR_BUILDS_DIR, QUICK_BUILDS_DIR, TEMPLATES_DIR, SITE_CONFIG
    BASE_DIR = os.path.abspath(base)
    MAJOR_BUILDS_DIR = os.path.join(BASE_DIR, 'major-builds')
    QUICK_BUILDS_DIR = os.path.join(BASE_DIR, 'quick-builds')
    TEMPLATES_DIR = os.path.join(BASE_DIR, 'templates')
    site_config_path = os.path.join(BASE_DIR, 'site.json')
    if os.path.exists(site_config_path):
        with open(site_config_path, encoding='utf-8') as f:
            SITE_CONFIG = json.load(f)


SITE_URL = os.environ.get('SITE_URL', 'https://example.com').rstrip('/')
GA_MEASUREMENT_ID = os.environ.get('GA_MEASUREMENT_ID', '').strip()
VIDEO_EXTENSIONS = ('.mp4', '.mov', '.webm')
IMAGE_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.webp')
MEDIA_EXTENSIONS = IMAGE_EXTENSIONS + VIDEO_EXTENSIONS
BUILD_SLUG_PATTERN = re.compile(r'[a-z0-9](?:[a-z0-9+-]*[a-z0-9])?')
BUILD_CONFIG_KEYS = {
    'title', 'subtitle', 'description', 'tags', 'dates', 'story',
    'status', 'cover_image', 'hero_video', 'next_steps', 'media_descriptions',
    'photos', 'published_date',
}

SITE_CONFIG = {}
site_config_path = os.path.join(BASE_DIR, 'site.json')
if os.path.exists(site_config_path):
    with open(site_config_path, encoding='utf-8') as f:
        SITE_CONFIG = json.load(f)

def get_site_config(key, default=''):
    return SITE_CONFIG.get(key, default)

def apply_site_config(html_str):
    return (html_str
        .replace('{{ AUTHOR_NAME }}', get_site_config('author_name', 'Author Name'))
        .replace('{{ ROLE_TITLE }}', get_site_config('role_title', 'Role Title'))
        .replace('{{ META_DESCRIPTION }}', escape(get_site_config('meta_description', '')))
        .replace('{{ BIO_HTML }}', get_site_config('bio_html', ''))
        .replace('{{ LINKEDIN_URL }}', escape(get_site_config('social_links', {}).get('linkedin', '#')))
        .replace('{{ GITHUB_URL }}', escape(get_site_config('social_links', {}).get('github', '#')))
        .replace('{{ SITE_SOURCE_URL }}', escape(get_site_config('site_source_url', '#')))
        .replace('{{ EMAIL_URL }}', escape(get_site_config('social_links', {}).get('email', '#')))
    )


def validate_build_slug(slug):
    if not isinstance(slug, str) or not BUILD_SLUG_PATTERN.fullmatch(slug):
        raise ValueError(
            f"Invalid build directory '{slug}'. Build directory names must use lowercase letters, "
            "digits, hyphens, and plus signs."
        )


def is_safe_media_filename(filename):
    return (
        isinstance(filename, str)
        and filename == os.path.basename(filename)
        and filename not in {'.', '..'}
        and not any(character in filename for character in ('/', '\\', '\x00'))
    )


def validate_string_field(config, slug, field):
    if field in config and not isinstance(config[field], str):
        raise ValueError(f"[{slug}] '{field}' must be a string.")


def validate_build_config(config, slug):
    """Validate the supported build.json shape before rendering or processing media."""
    if not isinstance(config, dict):
        raise ValueError(f"[{slug}] build.json must contain a JSON object.")

    unknown_keys = sorted(set(config) - BUILD_CONFIG_KEYS)
    if unknown_keys:
        raise ValueError(f"[{slug}] build.json has unsupported field(s): {', '.join(unknown_keys)}.")

    for field in ('title', 'subtitle', 'description', 'dates', 'story', 'status', 'cover_image', 'hero_video'):
        validate_string_field(config, slug, field)

    if 'published_date' in config:
        value = config['published_date']
        if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
            raise ValueError(f"[{slug}] 'published_date' must be YYYY-MM-DD.")
        try:
            datetime.strptime(value, '%Y-%m-%d')
        except ValueError as error:
            raise ValueError(f"[{slug}] 'published_date' must be a valid date.") from error

    if 'tags' in config:
        tags = config['tags']
        if not isinstance(tags, list) or not tags or any(not isinstance(tag, str) or not tag.strip() for tag in tags):
            raise ValueError(f"[{slug}] 'tags' must be a non-empty list of non-empty strings.")

    if 'next_steps' in config:
        steps = config['next_steps']
        if not isinstance(steps, list) or any(not isinstance(step, str) or not step.strip() for step in steps):
            raise ValueError(f"[{slug}] 'next_steps' must be a list of non-empty strings.")

    if 'photos' in config:
        photos = config['photos']
        if not isinstance(photos, dict):
            raise ValueError(f"[{slug}] 'photos' must be an object keyed by filename.")
        for filename, index in photos.items():
            if not isinstance(filename, str) or not is_safe_media_filename(filename):
                raise ValueError(f"[{slug}] photo keys must be plain media filenames.")
            if not isinstance(index, int) or isinstance(index, bool) or index < 0:
                raise ValueError(f"[{slug}] photo index for '{filename}' must be a non-negative integer.")

    if 'media_descriptions' in config:
        descriptions = config['media_descriptions']
        if not isinstance(descriptions, dict):
            raise ValueError(f"[{slug}] 'media_descriptions' must be an object keyed by filename.")
        for filename, comments in descriptions.items():
            if not isinstance(filename, str) or not is_safe_media_filename(filename):
                raise ValueError(f"[{slug}] media description keys must be plain media filenames.")
            values = [comments] if isinstance(comments, str) else comments
            if not isinstance(values, list) or not values or any(
                not isinstance(comment, str) or not comment.strip() for comment in values
            ):
                raise ValueError(
                    f"[{slug}] media description for '{filename}' must be a string or non-empty list of non-empty strings."
                )


def validate_media_references(config, slug, raw_files):
    """Ensure configured media names are safe, present, and of the expected type."""
    media_files = set(raw_files)
    for field, extensions in (('cover_image', IMAGE_EXTENSIONS), ('hero_video', VIDEO_EXTENSIONS)):
        filename = config.get(field)
        if not filename:
            continue
        if not is_safe_media_filename(filename):
            raise ValueError(f"[{slug}] '{field}' must be a plain filename, not a path.")
        if filename not in media_files:
            raise ValueError(f"[{slug}] '{field}' references missing media file '{filename}'.")
        if not filename.lower().endswith(extensions):
            expected = 'image' if field == 'cover_image' else 'video'
            raise ValueError(f"[{slug}] '{field}' must reference an {expected} file: '{filename}'.")

    for filename in config.get('photos', {}):
        if filename not in media_files:
            raise ValueError(f"[{slug}] photos references missing media file '{filename}'.")

    for filename in config.get('media_descriptions', {}):
        if filename not in media_files:
            raise ValueError(f"[{slug}] media_descriptions references missing media file '{filename}'.")

def load_template(name):
    path = os.path.join(TEMPLATES_DIR, name)
    with open(path, encoding='utf-8') as f:
        return f.read()

def analytics_snippet(title='', slug='', build_type=''):
    if not GA_MEASUREMENT_ID:
        return ''
    config = {k: v for k, v in {
        'project_title': title, 'project_slug': slug, 'build_type': build_type
    }.items() if v}
    config_arg = f", {json.dumps(config)}" if config else ''
    return f'''<!-- Analytics is enabled only when GA_MEASUREMENT_ID is configured externally. -->
  <script async src="https://www.googletagmanager.com/gtag/js?id={escape(GA_MEASUREMENT_ID, quote=True)}"></script>
  <script>window.dataLayer = window.dataLayer || []; function gtag(){{dataLayer.push(arguments);}} gtag('js', new Date()); gtag('config', {json.dumps(GA_MEASUREMENT_ID)}{config_arg});</script>'''

DATE_IN_FILENAME = re.compile(
    r'(?<!\d)'
    r'(?P<year>(?:19|20)\d{2})'
    r'(?P<date_separator>[-_.]?)'
    r'(?P<month>0[1-9]|1[0-2])'
    r'(?P=date_separator)'
    r'(?P<day>0[1-9]|[12]\d|3[01])'
    r'(?:'
    r'(?:[T _-]+|\s+at\s+)'
    r'(?P<hour>[01]\d|2[0-3])'
    r'[:._-]?(?P<minute>[0-5]\d)'
    r'(?:[:._-]?(?P<second>[0-5]\d)(?:\d{3})?)?'
    r')?'
    r'(?!\d)',
    re.IGNORECASE,
)


def parse_media_datetime(filename):
    """Extract an unambiguous ISO-style date (and optional time) from a filename, or None."""
    match = DATE_IN_FILENAME.search(filename)
    if not match:
        return None

    values = match.groupdict()
    try:
        return datetime(
            int(values['year']), int(values['month']), int(values['day']),
            int(values['hour'] or 0), int(values['minute'] or 0), int(values['second'] or 0),
        )
    except ValueError:
        return None


def parse_photo_date(filename):
    dt = parse_media_datetime(filename)
    if not dt:
        return '', ''
    return dt.strftime('%B %-d, %Y'), dt.strftime('%b %-d, %Y')


def get_photo_sort_key(filename):
    dt = parse_media_datetime(filename)
    if not dt:
        return (9999, 99, 99, 99, 99, 99)
    return (dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)

def strip_exif_from_file(filepath):
    """Losslessly strips APP1 (EXIF / GPS / device metadata / XMP) from JPEG files."""
    try:
        with open(filepath, 'rb') as f:
            data = f.read()
        if not data.startswith(b'\xff\xd8'):
            return False
        pos = 2
        out = [data[:2]]
        has_exif = False
        while pos < len(data):
            if data[pos] != 0xff:
                out.append(data[pos:])
                break
            marker = data[pos+1]
            if marker in (0xd8, 0xd9) or 0xd0 <= marker <= 0xd7:
                out.append(data[pos:pos+2])
                pos += 2
                continue
            length = int.from_bytes(data[pos+2:pos+4], 'big')
            segment = data[pos:pos+2+length]
            if marker == 0xe1:  # APP1 (EXIF, GPS, camera metadata)
                has_exif = True
            else:
                out.append(segment)
            pos += 2 + length
        if has_exif:
            with open(filepath, 'wb') as f:
                f.write(b''.join(out))
            return True
    except Exception as e:
        print(f"Error stripping EXIF from {filepath}: {e}")
    return False

def is_video_optimized(video_path):
    try:
        st = os.stat(video_path)
        key = (os.path.abspath(video_path), st.st_mtime, st.st_size)
        if key in _VIDEO_OPT_CACHE:
            return _VIDEO_OPT_CACHE[key]
    except OSError:
        key = None

    result = False
    try:
        cmd = ['ffprobe', '-v', 'error', '-show_entries', 'format_tags=comment', '-of', 'default=noprint_wrappers=1:nokey=1', video_path]
        res = subprocess.run(cmd, capture_output=True, text=True)
        result = 'optimized_by_site_generator' in res.stdout
    except Exception:
        result = False

    if key is not None:
        _VIDEO_OPT_CACHE[key] = result
    return result

def optimize_video_if_needed(video_path):
    """Re-encode video with libx264 + aac + faststart and strip metadata if > 25MB."""
    if not os.path.exists(video_path):
        return
    try:
        size_mb = os.path.getsize(video_path) / (1024 * 1024)
        if size_mb > 25 and not is_video_optimized(video_path):
            print(f"[Video Optimizer] Optimizing {os.path.basename(video_path)} ({size_mb:.1f} MB)...")
            extension = os.path.splitext(video_path)[1].lower()
            tmp_out = video_path + ".optimized" + extension
            common = [
                "ffmpeg", "-y", "-i", video_path,
                "-vf", "scale='min(1280,iw)':-2",
                "-pix_fmt", "yuv420p",
            ]
            if extension == '.webm':
                encoding = [
                    "-c:v", "libvpx-vp9", "-crf", "32", "-b:v", "0", "-cpu-used", "4",
                    "-c:a", "libopus", "-b:a", "128k",
                ]
            else:
                encoding = [
                    "-c:v", "libx264", "-crf", "26", "-preset", "faster",
                    "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
                    "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
                ]
            cmd = common + encoding + [
                "-metadata", "comment=optimized_by_site_generator", tmp_out
            ]
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if res.returncode == 0 and os.path.exists(tmp_out):
                new_size = os.path.getsize(tmp_out) / (1024 * 1024)
                os.replace(tmp_out, video_path)
                print(f"[Video Optimizer] Successfully compressed {os.path.basename(video_path)}: {size_mb:.1f}MB -> {new_size:.1f}MB")
            elif os.path.exists(tmp_out):
                os.remove(tmp_out)
    except Exception as e:
        print(f"[Video Optimizer] Error optimizing {video_path}: {e}")

def compute_sha256(filepath):
    try:
        st = os.stat(filepath)
        key = (os.path.abspath(filepath), st.st_mtime, st.st_size)
        if key in _SHA256_CACHE:
            return _SHA256_CACHE[key]
    except OSError:
        key = None

    hasher = hashlib.sha256()
    with open(filepath, 'rb') as f:
        while chunk := f.read(65536):
            hasher.update(chunk)
    digest = hasher.hexdigest()
    if key is not None:
        _SHA256_CACHE[key] = digest
    return digest

def deduplicate_project_media(folder_path, raw_files, slug):
    """
    Detects exact SHA-256 duplicate media files and removes the redundant file.
    Always preserves the canonical filename (shorter name, without ' 2' or '(1)').
    """
    seen_hashes = {}
    files_to_remove = set()

    # Sort so that canonical names without ' 2' or 'copy' are processed first
    sorted_files = sorted(raw_files, key=lambda x: (len(x), x))
    for f in sorted_files:
        f_path = os.path.join(folder_path, f)
        if not os.path.isfile(f_path):
            continue
        h = compute_sha256(f_path)
        if h in seen_hashes:
            canonical_file = seen_hashes[h]
            print(f"[{slug}] Auto-detected duplicate: '{f}' matches '{canonical_file}'. Removing duplicate.")
            try:
                os.remove(f_path)
                files_to_remove.add(f)
            except OSError as e:
                print(f"[{slug}] Error removing duplicate {f}: {e}")
        else:
            seen_hashes[h] = f

    return [f for f in raw_files if f not in files_to_remove]

def optimize_full_photo(photo_path, max_dim=2560, quality=85):
    """
    Downscales extremely large full-size camera photos (> 2560px or > 2.5MB)
    to a web-optimized JPEG with progressive encoding, saving 70-80% bandwidth
    while preserving high detail for lightbox zooming.
    """
    if not os.path.exists(photo_path):
        return
    try:
        size_bytes = os.path.getsize(photo_path)
        with Image.open(photo_path) as img:
            w, h = img.size
            if max(w, h) > max_dim or size_bytes > 2.5 * 1024 * 1024:
                scale = min(1.0, max_dim / max(w, h)) if max(w, h) > max_dim else 1.0
                new_w, new_h = int(round(w * scale)), int(round(h * scale))
                if scale < 1.0:
                    img_res = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
                else:
                    img_res = img.copy()
                
                extension = os.path.splitext(photo_path)[1].lower()
                tmp_dst = os.path.join(os.path.dirname(photo_path), "." + os.path.basename(photo_path) + ".tmp" + extension)
                if extension in ('.jpg', '.jpeg'):
                    if img_res.mode not in ('RGB', 'L'):
                        img_res = img_res.convert('RGB')
                    img_res.save(tmp_dst, 'JPEG', quality=quality, optimize=True, progressive=True)
                elif extension == '.png':
                    img_res.save(tmp_dst, 'PNG', optimize=True)
                elif extension == '.webp':
                    img_res.save(tmp_dst, 'WEBP', quality=quality, method=6)
                else:
                    return False
                new_size = os.path.getsize(tmp_dst)
                if new_size < size_bytes or scale < 1.0:
                    os.replace(tmp_dst, photo_path)
                    print(f"[Photo Optimizer] Optimized {os.path.basename(photo_path)}: {size_bytes/(1024*1024):.1f}MB -> {new_size/(1024*1024):.1f}MB ({new_w}x{new_h})")
                    return True
                elif os.path.exists(tmp_dst):
                    os.remove(tmp_dst)
    except Exception as e:
        print(f"[Photo Optimizer] Error optimizing {photo_path}: {e}")
    return False

def get_video_metadata(video_path):
    """
    Returns (width, height, aspect_ratio, is_portrait, duration) using ffprobe.
    """
    try:
        st = os.stat(video_path)
        key = (os.path.abspath(video_path), st.st_mtime, st.st_size)
        if key in _VIDEO_META_CACHE:
            return _VIDEO_META_CACHE[key]
    except OSError:
        key = None

    try:
        cmd = [
            'ffprobe', '-v', 'error',
            '-show_entries', 'format=duration:stream=width,height',
            '-of', 'default=noprint_wrappers=1:nokey=1',
            video_path
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        lines = [line.strip() for line in res.stdout.strip().splitlines() if line.strip()]
        w = int(lines[0]) if len(lines) > 0 else 1920
        h = int(lines[1]) if len(lines) > 1 else 1080
        dur_raw = float(lines[2]) if len(lines) > 2 else 0.0
        ar = round(w / h, 3) if h > 0 else 1.778
        total_sec = int(round(dur_raw))
        mins = total_sec // 60
        secs = total_sec % 60
        dur_str = f"{mins}:{secs:02d}"
        cs_cmd = [
            'ffprobe', '-v', 'error',
            '-show_entries', 'stream=color_space,color_transfer,color_primaries',
            '-of', 'default=noprint_wrappers=1:nokey=1',
            video_path
        ]
        cs_res = subprocess.run(cs_cmd, capture_output=True, text=True)
        cs_lines = [line.strip() for line in cs_res.stdout.strip().splitlines() if line.strip()]
        color_transfer = cs_lines[1] if len(cs_lines) > 1 else ''
        color_space = cs_lines[0] if len(cs_lines) > 0 else ''

        meta = {
            'width': w,
            'height': h,
            'aspect_ratio': ar,
            'is_portrait': (h > w),
            'duration': dur_str,
            'color_transfer': color_transfer,
            'color_space': color_space
        }
        if key is not None:
            _VIDEO_META_CACHE[key] = meta
        return meta
    except Exception as e:
        print(f"ffprobe warning for {video_path}: {e}")
    meta = {
        'width': 1920,
        'height': 1080,
        'aspect_ratio': 1.778,
        'is_portrait': False,
        'duration': '',
        'color_transfer': '',
        'color_space': ''
    }
    if key is not None:
        _VIDEO_META_CACHE[key] = meta
    return meta

def video_mime_type(filename):
    ext = os.path.splitext(filename)[1].lower()
    # Chrome skips any <source> typed video/quicktime without trying it, even though it
    # plays H.264 .mov files, so .mov is deliberately declared as video/mp4.
    return {'.webm': 'video/webm'}.get(ext, 'video/mp4')

def ensure_video_poster(video_path, thumbs_dir):
    """Return a gallery-ready poster filename, extracting with color-space tone mapping when needed."""
    video_name = os.path.basename(video_path)
    base_name = os.path.splitext(video_name)[0]
    poster_fn = f"{base_name}_poster.jpg"
    poster_dst = os.path.join(thumbs_dir, poster_fn)
    poster_webp_fn = f"{base_name}_poster.webp"
    poster_webp_dst = os.path.join(thumbs_dir, poster_webp_fn)
    if not os.path.exists(poster_dst) or os.path.getmtime(video_path) > os.path.getmtime(poster_dst):
        try:
            # Check if video is HDR / HLG (arib-std-b67 / bt2020)
            meta = get_video_metadata(video_path)
            vf_filter = []
            if meta.get('color_transfer') == 'arib-std-b67' or 'bt2020' in meta.get('color_space', ''):
                vf_filter = ['-vf', 'colorspace=all=bt709:itrc=bt2020-10:iprimaries=bt2020:ispace=bt2020nc']

            cmd = [
                'ffmpeg', '-y', '-ss', '00:00:00.20', '-i', video_path
            ] + vf_filter + [
                '-frames:v', '1', '-update', '1', '-q:v', '2', poster_dst
            ]
            result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if result.returncode != 0:
                # Fallback without colorspace filter if unsupported
                cmd_fallback = [
                    'ffmpeg', '-y', '-ss', '00:00:00.20', '-i', video_path,
                    '-frames:v', '1', '-update', '1', '-q:v', '2', poster_dst
                ]
                subprocess.run(cmd_fallback, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            strip_exif_from_file(poster_dst)
            print(f"Extracted video poster with tone mapping: {poster_fn}")
        except Exception as e:
            print(f"Error extracting video poster for {video_name}: {e}")
            return ''

    if os.path.exists(poster_dst):
        if not os.path.exists(poster_webp_dst) or os.path.getmtime(poster_dst) > os.path.getmtime(poster_webp_dst):
            try:
                with Image.open(poster_dst) as img:
                    # Step quality down for unusually detailed frames so posters
                    # stay within the 150 KB WebP budget enforced by the tests.
                    for quality in (82, 76, 70, 64, 58):
                        img.save(poster_webp_dst, 'WEBP', quality=quality)
                        if os.path.getsize(poster_webp_dst) <= POSTER_WEBP_BUDGET_BYTES:
                            break
                print(f"Generated WebP video poster: {poster_webp_fn}")
            except Exception as e:
                print(f"Error generating WebP video poster for {video_name}: {e}")

    return poster_fn if os.path.exists(poster_dst) else ''

def get_image_aspect_ratio(img_path):
    """Return aspect ratio (w/h) for an image, cached by mtime and size."""
    try:
        st = os.stat(img_path)
        key = (os.path.abspath(img_path), st.st_mtime, st.st_size)
        if key in _IMAGE_AR_CACHE:
            return _IMAGE_AR_CACHE[key]
    except OSError:
        key = None

    ar = 1.333
    try:
        with Image.open(img_path) as img:
            w, h = img.size
            if h > 0:
                ar = round(w / h, 3)
    except Exception:
        pass

    if key is not None:
        _IMAGE_AR_CACHE[key] = ar
    return ar

def process_single_media_file(media_dir, thumbs_dir, filename, slug):
    """
    Fast-path processing for a single media file: optimizes image/video and
    generates its thumbnails immediately.
    """
    full_path = os.path.join(media_dir, filename)
    if not os.path.exists(full_path):
        return
    f_lower = filename.lower()
    os.makedirs(thumbs_dir, exist_ok=True)

    if f_lower.endswith(IMAGE_EXTENSIONS):
        optimize_full_photo(full_path, max_dim=2560, quality=85)
        if f_lower.endswith(('.jpg', '.jpeg')):
            strip_exif_from_file(full_path)

        stem = os.path.splitext(filename)[0]
        dst_orig = os.path.join(thumbs_dir, filename)
        dst_webp = os.path.join(thumbs_dir, f"{stem}.webp")

        try:
            with Image.open(full_path) as img:
                img.thumbnail((600, 600), Image.Resampling.LANCZOS)
                if img.mode in ('RGBA', 'P') and not f_lower.endswith('.png'):
                    img = img.convert('RGB')
                img.save(dst_orig, optimize=True, quality=82)
                if f_lower.endswith('.png') and os.path.getsize(dst_orig) > 500 * 1024:
                    img.quantize(colors=256, method=Image.Quantize.FASTOCTREE).save(dst_orig, optimize=True)
                img.save(dst_webp, 'WEBP', quality=80)
                print(f"[{slug}] Generated thumbnails for {filename}")
        except Exception as e:
            print(f"[{slug}] Error generating thumbnail for {filename}: {e}")

    elif f_lower.endswith(VIDEO_EXTENSIONS):
        optimize_video_if_needed(full_path)
        ensure_video_poster(full_path, thumbs_dir)


def gallery_summary(media):
    photo_count = sum(1 for item in media if item['type'] == 'image')
    video_count = sum(1 for item in media if item['type'] == 'video')
    parts = []
    if photo_count:
        parts.append(f"{photo_count} {'Photo' if photo_count == 1 else 'Photos'}")
    if video_count:
        parts.append(f"{video_count} {'Video' if video_count == 1 else 'Videos'}")
    return ' &bull; '.join(parts) if parts else 'No Media Yet'

def load_media_descriptions(config, slug):
    """Return filename-to-comments, accepting a string or a list of strings."""
    descriptions = config.get('media_descriptions', {})
    if not isinstance(descriptions, dict):
        print(f"[{slug}] Warning: 'media_descriptions' must be an object keyed by filename.")
        return {}
    comments = {}
    for filename, value in descriptions.items():
        if not isinstance(filename, str):
            continue
        values = [value] if isinstance(value, str) else value
        if not isinstance(values, list):
            print(f"[{slug}] Warning: Description for '{filename}' must be a string or list of strings.")
            continue
        valid_comments = [comment.strip() for comment in values if isinstance(comment, str) and comment.strip()]
        if valid_comments:
            comments[filename] = valid_comments
    return comments

def json_for_script(value):
    """Serialize JSON safely for embedding in an inline script element."""
    return json.dumps(value, separators=(',', ':')).replace('<', '\\u003c')

def render_gallery_card(item, title, index):
    thumb_attr = escape(item.get('thumb', ''), quote=True)
    thumb_webp_attr = escape(quote(item.get('thumb_webp', ''), safe='/'), quote=True)
    date_attr = escape(item.get('short_date', ''), quote=True)
    media_type = item.get('type', 'image')
    card_class = 'photo-card video-card' if media_type == 'video' else 'photo-card'
    label = f"Play {title} build video" if media_type == 'video' else f"Open {title} build photo"
    if item.get('comments'):
        label += " with comments"
    alt = f"{title} build video thumbnail" if media_type == 'video' else f"{title} build photo"

    if media_type == 'video':
        duration_text = escape(item.get('duration', ''), quote=True)
        duration_span = f'<span class="video-duration-text">{duration_text}</span>' if duration_text else ''
        media_indicator = f'''
        <span class="video-duration-badge">
          {duration_span}
          <svg viewBox="0 0 24 24" class="video-badge-icon" aria-hidden="true"><circle cx="12" cy="12" r="9.5" stroke="currentColor" stroke-width="2" fill="none"/><polygon points="10,7.5 16.5,12 10,16.5" fill="currentColor"/></svg>
        </span>'''
    else:
        media_indicator = '''
        <span class="photo-expand-icon" aria-hidden="true">
          <svg viewBox="0 0 24 24"><path d="M15 3h6v6m-6-6l6 6M9 21H3v-6m6 6L3 15"/></svg>
        </span>'''

    fn_id = escape(item.get('filename', ''), quote=True)
    if thumb_webp_attr:
        picture_markup = f'''<picture>
          <source type="image/webp" srcset="{thumb_webp_attr}">
          <img src="{thumb_attr}" alt="{escape(alt, quote=True)}" loading="lazy">
        </picture>'''
    else:
        picture_markup = f'<img src="{thumb_attr}" alt="{escape(alt, quote=True)}" loading="lazy">'

    description_indicator = ''
    if item.get('comments'):
        description_indicator = '''
        <span class="photo-description-indicator" aria-hidden="true">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a4 4 0 0 1-4 4H8l-5 3V7a4 4 0 0 1 4-4h10a4 4 0 0 1 4 4z"></path><path d="M8 9h8M8 13h5"></path></svg>
        </span>'''

    date_pill = f'<span class="photo-date-pill">{date_attr}</span>' if date_attr else ''
    return f'''
      <button type="button" id="{fn_id}" data-filename="{fn_id}" class="{card_class}" style="--ar: {item.get('aspect_ratio', 1.333)};" onclick="openLightbox('{fn_id}')" aria-label="{escape(label, quote=True)}">
        {picture_markup}
        {date_pill}{description_indicator}{media_indicator}
      </button>'''

def render_story_box(story_html):
    if not story_html:
        return ''
    return f'''
    <section class="narrative-box">
      <h2 class="narrative-heading">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 3h6a4 4 0 0 1 4 4v14a3 3 0 0 0-3-3H2z"></path><path d="M22 3h-6a4 4 0 0 0-4 4v14a3 3 0 0 1 3-3h7z"></path></svg>
        <span>The Build Story</span>
      </h2>
      <div class="narrative-collapsible" id="narrativeCollapsible">
        <div class="narrative-content" id="narrativeContent">
          {story_html}
        </div>
        <div class="narrative-fade" id="narrativeFade"></div>
      </div>
      <div class="narrative-toggle-wrap" id="narrativeToggleWrap">
        <button class="narrative-toggle-btn" id="narrativeToggleBtn" onclick="toggleNarrative()">
          <span id="narrativeToggleText">Read full story</span>
          <svg class="narrative-toggle-icon" id="narrativeToggleIcon" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"></polyline></svg>
        </button>
      </div>
    </section>'''

def render_next_steps(next_steps):
    if not next_steps:
        return ''
    items_html = []
    for step in next_steps:
        items_html.append(f'        <li class="next-step-item">{escape(step)}</li>')
    
    return f'''
    <section class="next-steps-box">
      <div class="next-steps-header">
        <div class="next-steps-title-wrap">
          <svg class="next-steps-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <polygon points="12 2 2 7 12 12 22 7 12 2"></polygon>
            <polyline points="2 17 12 22 22 17"></polyline>
            <polyline points="2 12 12 17 22 12"></polyline>
          </svg>
          <h2 class="next-steps-title">Next Steps &amp; Planned Upgrades</h2>
        </div>
      </div>
      <ul class="next-steps-list">
{'\n'.join(items_html)}
      </ul>
    </section>'''

def process_build_dir(base_dir, slug, url_prefix):
    validate_build_slug(slug)
    folder_path = os.path.join(base_dir, slug)
    config_path = os.path.join(folder_path, 'build.json')

    config = {}
    if os.path.exists(config_path) and os.path.getsize(config_path) > 0:
        try:
            with open(config_path, encoding='utf-8') as f:
                config = json.load(f)
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError(f"[{slug}] Could not parse build.json: {error}") from error
    validate_build_config(config, slug)

    defaults = {
        'title': slug.replace('-', ' ').title(),
        'subtitle': 'Hardware and electronics build project',
        'description': '',
        'tags': ['Hardware'],
        'dates': 'Active',
        'story': '<p>Build details coming soon.</p>'
    }
    for k, v in defaults.items():
        if k not in config or not config[k]:
            config[k] = v

    media_dir = os.path.join(folder_path, 'media')
    if not os.path.exists(media_dir):
        raw_files = []
    else:
        raw_files = [f for f in os.listdir(media_dir)
                     if not f.startswith('.')
                     and '.optimized.' not in f.lower()]

    validate_media_references(config, slug, raw_files)
    media_descriptions = load_media_descriptions(config, slug)
    thumbs_dir = os.path.join(folder_path, 'thumbs')
    os.makedirs(thumbs_dir, exist_ok=True)

    # 1. Deduplicate media files by SHA-256 hash
    raw_files = deduplicate_project_media(media_dir, raw_files, slug)

    # 2. Sanitize photos (EXIF) and optimize oversized full-size photos
    for f in raw_files:
        if f.lower().endswith(IMAGE_EXTENSIONS):
            full_path = os.path.join(media_dir, f)
            optimize_full_photo(full_path, max_dim=2560, quality=85)
            if f.lower().endswith(('.jpg', '.jpeg')):
                strip_exif_from_file(full_path)

    # 3. Prune deleted thumbnails
    raw_stems = {os.path.splitext(f)[0] for f in raw_files}
    for thumb in os.listdir(thumbs_dir):
        thumb_stem = os.path.splitext(thumb)[0]
        is_poster = thumb.endswith(('_poster.jpg', '_poster.webp'))
        is_stem_valid = (thumb in raw_files) or is_poster or (thumb_stem in raw_stems)
        if not is_stem_valid:
            try:
                os.remove(os.path.join(thumbs_dir, thumb))
                print(f"[{slug}] Pruned deleted thumbnail: {thumb}")
            except OSError:
                pass

    # 4. Generate missing thumbnails (WebP with JPEG fallback)
    for f in raw_files:
        f_lower = f.lower()
        if f_lower.endswith(IMAGE_EXTENSIONS):
            src = os.path.join(media_dir, f)
            stem = os.path.splitext(f)[0]
            dst_orig = os.path.join(thumbs_dir, f)
            dst_webp = os.path.join(thumbs_dir, f"{stem}.webp")

            # Ensure standard/fallback thumbnail exists
            if not os.path.exists(dst_orig) or os.path.getmtime(src) > os.path.getmtime(dst_orig):
                try:
                    with Image.open(src) as img:
                        img.thumbnail((600, 600), Image.Resampling.LANCZOS)
                        if img.mode in ('RGBA', 'P') and not f_lower.endswith('.png'):
                            img = img.convert('RGB')
                        img.save(dst_orig, optimize=True, quality=82)
                        if f_lower.endswith('.png') and os.path.getsize(dst_orig) > 500 * 1024:
                            img.quantize(colors=256, method=Image.Quantize.FASTOCTREE).save(dst_orig, optimize=True)
                        print(f"[{slug}] Generated thumbnail: {f}")
                except Exception as e:
                    print(f"[{slug}] Error thumbnailing {f}: {e}")

            # Ensure modern WebP companion thumbnail exists
            if not os.path.exists(dst_webp) or (os.path.exists(dst_orig) and os.path.getmtime(dst_orig) > os.path.getmtime(dst_webp)):
                try:
                    thumb_src = dst_orig if os.path.exists(dst_orig) else src
                    with Image.open(thumb_src) as img:
                        if not os.path.exists(dst_orig):
                            img.thumbnail((600, 600), Image.Resampling.LANCZOS)
                        if img.mode in ('RGBA', 'P') and not f_lower.endswith('.png'):
                            img = img.convert('RGB')
                        img.save(dst_webp, 'WEBP', quality=80)
                        print(f"[{slug}] Generated WebP thumbnail: {stem}.webp")
                except Exception as e:
                    print(f"[{slug}] Error generating WebP thumbnail {stem}.webp: {e}")

    # 4. Check for videos to optimize
    for f in raw_files:
        if f.lower().endswith(VIDEO_EXTENSIONS):
            optimize_video_if_needed(os.path.join(media_dir, f))

    # 5. Collect media files
    raw_files.sort()
    photos = []
    videos = []

    for f in raw_files:
        f_lower = f.lower()
        if f_lower.endswith(('.mp4', '.mov', '.webm')):
            videos.append(f)
        elif f_lower.endswith(IMAGE_EXTENSIONS):
            date_str, short_date = parse_photo_date(f)
            src = os.path.join(media_dir, f)
            thumb = os.path.join(thumbs_dir, f)
            ar = get_image_aspect_ratio(thumb if os.path.exists(thumb) else src)

            thumb_stem = os.path.splitext(f)[0]
            photos.append({
                'type': 'image',
                'filename': f,
                'full': f"{url_prefix}/{slug}/media/{f}",
                'thumb': f"{url_prefix}/{slug}/thumbs/{f}",
                'thumb_webp': f"{url_prefix}/{slug}/thumbs/{thumb_stem}.webp",
                'date': date_str,
                'short_date': short_date,
                'aspect_ratio': ar,
                'comments': media_descriptions.get(f, [])
            })

    photo_indexes = config.get('photos', {})

    def get_media_sort_key(item_or_filename):
        filename = item_or_filename['filename'] if isinstance(item_or_filename, dict) else item_or_filename
        if filename in photo_indexes:
            return (0, photo_indexes[filename], filename)
        dt = parse_media_datetime(filename)
        dt_tuple = (dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second) if dt else (9999, 99, 99, 99, 99, 99)
        return (1, dt_tuple, filename)

    # Sort photos based on explicit index (or chronological fallback)
    photos.sort(key=get_media_sort_key)

    # Determine cover image: check build.json config first, fallback to latest photo
    configured_cover = config.get('cover_image', '')
    if configured_cover and os.path.exists(os.path.join(media_dir, configured_cover)):
        cover_image = configured_cover
    else:
        if configured_cover:
            print(f"[{slug}] Note: Configured cover_image '{configured_cover}' not found, defaulting.")
        cover_image = photos[-1]['filename'] if photos else ''

    # Determine hero video: check build.json config first
    configured_video = config.get('hero_video') or ''
    if configured_video and os.path.exists(os.path.join(media_dir, configured_video)):
        hero_video = configured_video
    elif configured_video:
        print(f"[{slug}] Note: Configured hero_video '{configured_video}' not found.")
        hero_video = ''
    elif videos:
        hero_video = videos[0]
    else:
        hero_video = ''

    # Extract first frame as hero video poster thumbnail.
    hero_video_poster = ''
    if hero_video:
        vid_src = os.path.join(media_dir, hero_video)
        hero_video_poster = ensure_video_poster(vid_src, thumbs_dir)

    # Add all videos (including hero video) to the chronological gallery.
    gallery_videos = []
    for video_fn in videos:
        video_path = os.path.join(media_dir, video_fn)
        poster_fn = ensure_video_poster(video_path, thumbs_dir)
        if not poster_fn:
            print(f"[{slug}] Warning: No poster generated for gallery video {video_fn}; skipping it.")
            continue
        date_str, short_date = parse_photo_date(video_fn)
        meta = get_video_metadata(video_path)
        poster_stem = os.path.splitext(poster_fn)[0]
        gallery_videos.append({
            'type': 'video',
            'filename': video_fn,
            'full': f"{url_prefix}/{slug}/media/{video_fn}",
            'thumb': f"{url_prefix}/{slug}/thumbs/{poster_fn}",
            'thumb_webp': f"{url_prefix}/{slug}/thumbs/{poster_stem}.webp",
            'date': date_str,
            'short_date': short_date,
            'aspect_ratio': meta['aspect_ratio'],
            'duration': meta.get('duration', ''),
            'mime_type': video_mime_type(video_fn),
            'comments': media_descriptions.get(video_fn, [])
        })

    gallery = photos + gallery_videos
    gallery.sort(key=get_media_sort_key)

    return {
        'slug': slug,
        'title': config.get('title', slug),
        'subtitle': config.get('subtitle', ''),
        'description': config.get('description', ''),
        'tags': config.get('tags', []),
        'dates': config.get('dates', ''),
        'story': config.get('story', ''),
        'status': config.get('status', ''),
        'cover_image': cover_image,
        'hero_video': hero_video,
        'hero_video_poster': hero_video_poster,
        'next_steps': config.get('next_steps', []),
        'photos': photos,
        'videos': videos,
        'gallery': gallery,
        'url_prefix': url_prefix
    }

def order_projects(projects, build_type):
    """Put new projects first, then apply the saved site-wide sequence."""
    orders = get_site_config('project_order', {})
    if not isinstance(orders, dict) or set(orders) - {'major-builds', 'quick-builds'}:
        raise ValueError("site.json 'project_order' must map build types to lists of project slugs.")
    for kind, slugs in orders.items():
        if not isinstance(slugs, list) or any(not isinstance(slug, str) for slug in slugs):
            raise ValueError(f"site.json project_order.{kind} must be a list of project slugs.")
        for slug in slugs:
            validate_build_slug(slug)
        if len(slugs) != len(set(slugs)):
            raise ValueError(f"site.json project_order.{kind} contains duplicate slugs.")
    ranks = {slug: index for index, slug in enumerate(orders.get(build_type, []))}
    return sorted(projects, key=lambda project: (
        1 if project['slug'] in ranks else 0,
        ranks.get(project['slug'], 0), project['slug'],
    ))


def get_all_build_nav_items():
    """Quickly read titles and subtitles for navigation from all build.json files."""
    major_items = []
    if os.path.exists(MAJOR_BUILDS_DIR):
        for s in sorted(os.listdir(MAJOR_BUILDS_DIR)):
            if s.startswith('.'):
                continue
            config_path = os.path.join(MAJOR_BUILDS_DIR, s, 'build.json')
            if os.path.isfile(config_path):
                try:
                    with open(config_path, encoding='utf-8') as f:
                        cfg = json.load(f)
                except Exception:
                    cfg = {}
                major_items.append({
                    'slug': s,
                    'title': cfg.get('title', s),
                    'subtitle': cfg.get('subtitle', '')
                })
        major_items = order_projects(major_items, 'major-builds')

    quick_items = []
    if os.path.exists(QUICK_BUILDS_DIR):
        for s in sorted(os.listdir(QUICK_BUILDS_DIR)):
            if s.startswith('.'):
                continue
            config_path = os.path.join(QUICK_BUILDS_DIR, s, 'build.json')
            if os.path.isfile(config_path):
                try:
                    with open(config_path, encoding='utf-8') as f:
                        cfg = json.load(f)
                except Exception:
                    cfg = {}
                quick_items.append({
                    'slug': s,
                    'title': cfg.get('title', s),
                    'subtitle': cfg.get('subtitle', '')
                })
        quick_items = order_projects(quick_items, 'quick-builds')

    return major_items, quick_items


def render_nav(active_type, active_slug='', major_nav=None, quick_nav=None):
    if major_nav is None or quick_nav is None:
        major_nav, quick_nav = get_all_build_nav_items()

    home_cls = ' class="nav-item-link active-nav"' if active_type == 'home' else ' class="nav-item-link"'
    major_trigger_cls = 'nav-item-link nav-dropdown-trigger active-nav' if active_type == 'major' else 'nav-item-link nav-dropdown-trigger'
    quick_trigger_cls = 'nav-item-link nav-dropdown-trigger active-nav' if active_type == 'quick' else 'nav-item-link nav-dropdown-trigger'

    major_items = []
    for b in major_nav:
        item_act = ' is-active' if (active_type == 'major' and b['slug'] == active_slug) else ''
        subtitle = b['subtitle'] if b['subtitle'] else 'Hardware Build'
        major_items.append(f'''
              <a href="/major-builds/{b['slug']}/" class="nav-dropdown-item{item_act}">
                <div class="dropdown-item-content">
                  <span class="dropdown-item-title">{escape(b['title'])}</span>
                  <span class="dropdown-item-desc">{escape(subtitle)}</span>
                </div>
                <svg class="dropdown-item-arrow" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="9 18 15 12 9 6"/></svg>
              </a>''')

    quick_items = []
    for qb in quick_nav:
        item_act = ' is-active' if (active_type == 'quick' and qb['slug'] == active_slug) else ''
        subtitle = qb['subtitle'] if qb['subtitle'] else 'Quick Build'
        quick_items.append(f'''
              <a href="/quick-builds/{qb['slug']}/" class="nav-dropdown-item{item_act}">
                <div class="dropdown-item-content">
                  <span class="dropdown-item-title">{escape(qb['title'])}</span>
                  <span class="dropdown-item-desc">{escape(subtitle)}</span>
                </div>
                <svg class="dropdown-item-arrow" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="9 18 15 12 9 6"/></svg>
              </a>''')

    return f'''<a href="/"{home_cls}>Home</a>
        <div class="nav-dropdown" id="navMajorDropdown">
          <a href="/#major-builds" class="{major_trigger_cls}" aria-haspopup="true" aria-expanded="false">
            <span>Major Builds</span>
            <span class="nav-count-badge">{len(major_nav)}</span>
            <svg class="nav-chevron" width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="6 9 12 15 18 9"/></svg>
          </a>
          <div class="nav-dropdown-panel">
            <div class="nav-dropdown-header">
              <span class="dropdown-header-title">Major Builds</span>
              <span class="dropdown-header-subtitle">{len(major_nav)} Systems</span>
            </div>
            <div class="nav-dropdown-list">
              {''.join(major_items)}
            </div>
            <div class="nav-dropdown-footer">
              <a href="/#major-builds" class="dropdown-footer-link">
                <span>View All Major Builds</span>
                <span class="footer-arrow">&rarr;</span>
              </a>
            </div>
          </div>
        </div>
        <div class="nav-dropdown" id="navQuickDropdown">
          <a href="/#quick-builds" class="{quick_trigger_cls}" aria-haspopup="true" aria-expanded="false">
            <span>Quick Builds</span>
            <span class="nav-count-badge">{len(quick_nav)}</span>
            <svg class="nav-chevron" width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="6 9 12 15 18 9"/></svg>
          </a>
          <div class="nav-dropdown-panel">
            <div class="nav-dropdown-header">
              <span class="dropdown-header-title">Quick Builds</span>
              <span class="dropdown-header-subtitle">{len(quick_nav)} {'Make' if len(quick_nav) == 1 else 'Makes'}</span>
            </div>
            <div class="nav-dropdown-list">
              {''.join(quick_items)}
            </div>
            <div class="nav-dropdown-footer">
              <a href="/#quick-builds" class="dropdown-footer-link">
                <span>View All Quick Builds</span>
                <span class="footer-arrow">&rarr;</span>
              </a>
            </div>
          </div>
        </div>'''


def render_major_build_page(b, build_page_tmpl=None, build_id=None, major_nav=None, quick_nav=None):
    if build_page_tmpl is None:
        build_page_tmpl = load_template('build_page.html')
    if build_id is None:
        build_id = os.environ.get('BUILD_ID') or str(int(datetime.now().timestamp()))

    tags_html = '\n        '.join(f'<span class="tech-tag">{escape(tag)}</span>' for tag in b['tags'])
    story_box_html = render_story_box(b['story'])
    next_steps_html = render_next_steps(b.get('next_steps', []))

    if b['hero_video']:
        video_fn = b['hero_video']
        video_path = os.path.join(MAJOR_BUILDS_DIR, b['slug'], 'media', video_fn)
        meta = get_video_metadata(video_path)
        if b.get('hero_video_poster'):
            poster_attr = f' poster="/major-builds/{b["slug"]}/thumbs/{b["hero_video_poster"]}"'
        elif b["cover_image"]:
            poster_attr = f' poster="/major-builds/{b["slug"]}/thumbs/{b["cover_image"]}"'
        else:
            poster_attr = ''

        if meta['is_portrait']:
            hero_section_html = f'''
    <div class="hero-split-container">
      <div class="hero-portrait-col">
        <div class="hero-portrait-card">
          <div class="hero-portrait-header">
            <span class="hero-portrait-header-title">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><polygon points="5 3 19 12 5 21 5 3"/></svg>
              Build Demonstration
            </span>
          </div>
          <div class="hero-portrait-player-wrap">
            <video class="hero-portrait-player" controls preload="metadata" playsinline{poster_attr}>
              <source src="/major-builds/{b['slug']}/media/{video_fn}" type="{video_mime_type(video_fn)}">
              Your browser does not support HTML5 video.
            </video>
          </div>
        </div>
      </div>
      <div class="hero-story-col">
        {story_box_html}
      </div>
    </div>'''
            story_section_html = ''
            next_steps_section_html = next_steps_html
        else:
            ar = meta['aspect_ratio']
            hero_section_html = f'''
    <div class="hero-video-wrapper landscape-hero" style="max-width: 960px; margin: 1.5rem auto 2.25rem auto;">
      <div class="landscape-video-box" style="aspect-ratio: {ar}; width: 100%;">
        <video class="video-actual-player" controls preload="metadata" playsinline{poster_attr} style="width: 100%; height: 100%; object-fit: contain;">
          <source src="/major-builds/{b['slug']}/media/{video_fn}" type="{video_mime_type(video_fn)}">
          Your browser does not support HTML5 video.
        </video>
      </div>
    </div>'''
            story_section_html = story_box_html
            next_steps_section_html = next_steps_html
    else:
        hero_section_html = '''
    <div class="hero-video-wrapper placeholder-hero">
      <div class="hero-video-placeholder">
        <div class="video-play-btn">
          <svg viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg>
        </div>
        <div class="video-placeholder-title">Full Build &amp; Demonstration Video Coming Soon</div>
        <div class="video-placeholder-desc">A detailed walkthrough showing live operation, mechanical tolerances, and internal electronics.</div>
      </div>
    </div>'''
        story_section_html = story_box_html
        next_steps_section_html = next_steps_html

    media_html = [render_gallery_card(item, b['title'], idx)
                  for idx, item in enumerate(b['gallery'])]
    gallery_json = json_for_script(b['gallery'])

    og_image = f"{SITE_URL}/major-builds/{b['slug']}/thumbs/{b['cover_image']}" if b.get('cover_image') else f"{SITE_URL}/major-builds/claw-machine/thumbs/PXL_20260906_064952583.jpg"

    rendered_build = apply_site_config(build_page_tmpl
        .replace('{{ TITLE }}', escape(b['title'], quote=True))
        .replace('{{ SUBTITLE }}', escape(b['subtitle'], quote=True))
        .replace('{{ SLUG }}', b['slug'])
        .replace('{{ BUILD_TYPE }}', 'major')
        .replace('{{ BUILD_TYPE_LABEL }}', 'Major build')
        .replace('{{ BUILD_PATH }}', f"/major-builds/{b['slug']}/")
        .replace('{{ OG_IMAGE_URL }}', og_image)
        .replace('{{ DATES }}', b['dates'])
        .replace('{{ TAGS }}', tags_html)
        .replace('{{ BUILD_ID }}', build_id)
        .replace('{{ SITE_URL }}', SITE_URL)
        .replace('{{ ANALYTICS_SNIPPET }}', analytics_snippet(b['title'], b['slug'], 'major'))
        .replace('{{ NAV_LINKS }}', render_nav('major', b['slug'], major_nav, quick_nav))
        .replace('{{ HEADER_CONTENT }}', '')
        .replace('{{ BODY_CONTENT }}', '\n'.join((hero_section_html, story_section_html, next_steps_section_html)))
        .replace('{{ GALLERY_SUMMARY }}', gallery_summary(b['gallery']))
        .replace('{{ PHOTO_GRID }}', '\n'.join(media_html))
        .replace('{{ GALLERY_JSON }}', gallery_json))

    build_out = os.path.join(MAJOR_BUILDS_DIR, b['slug'], 'index.html')
    atomic_write(build_out, compact_html(rendered_build))
    print(f"Rendered major-builds/{b['slug']}/index.html ({len(b['gallery'])} media items)")
    return rendered_build


def render_quick_build_page(qb, build_page_tmpl=None, build_id=None, major_nav=None, quick_nav=None):
    if build_page_tmpl is None:
        build_page_tmpl = load_template('build_page.html')
    if build_id is None:
        build_id = os.environ.get('BUILD_ID') or str(int(datetime.now().timestamp()))

    tags_html = '\n        '.join(f'<span class="tech-tag">{escape(tag)}</span>' for tag in qb['tags'])

    if qb['gallery']:
        gallery_markup = '\n'.join(
            render_gallery_card(item, qb['title'], idx)
            for idx, item in enumerate(qb['gallery'])
        )
    else:
        gallery_markup = '''
      <div class="empty-photos-box" style="grid-column: 1 / -1; width: 100%;">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="M21 15l-5-5L5 21"/></svg>
        <div class="empty-photos-title">Photos In Progress</div>
        <div class="empty-photos-desc">Photos of the design, 3D printing process, and installed wall covers are being prepared.</div>
      </div>'''

    gallery_json = json_for_script(qb['gallery'])
    desc_html = f'<div class="build-description"><p>{escape(qb["description"])}</p></div>' if qb.get('description') else ''
    og_image = f"{SITE_URL}/quick-builds/{qb['slug']}/thumbs/{qb['cover_image']}" if qb.get('cover_image') else f"{SITE_URL}/major-builds/claw-machine/thumbs/PXL_20260906_064952583.jpg"

    rendered_qb = apply_site_config(build_page_tmpl
        .replace('{{ TITLE }}', escape(qb['title'], quote=True))
        .replace('{{ SUBTITLE }}', escape(qb['subtitle'], quote=True))
        .replace('{{ SLUG }}', qb['slug'])
        .replace('{{ BUILD_TYPE }}', 'quick')
        .replace('{{ BUILD_TYPE_LABEL }}', 'Quick build')
        .replace('{{ BUILD_PATH }}', f"/quick-builds/{qb['slug']}/")
        .replace('{{ OG_IMAGE_URL }}', og_image)
        .replace('{{ DATES }}', qb['dates'])
        .replace('{{ HEADER_CONTENT }}', desc_html)
        .replace('{{ BODY_CONTENT }}', '')
        .replace('{{ TAGS }}', tags_html)
        .replace('{{ BUILD_ID }}', build_id)
        .replace('{{ SITE_URL }}', SITE_URL)
        .replace('{{ ANALYTICS_SNIPPET }}', analytics_snippet(qb['title'], qb['slug'], 'quick'))
        .replace('{{ NAV_LINKS }}', render_nav('quick', qb['slug'], major_nav, quick_nav))
        .replace('{{ GALLERY_SUMMARY }}', gallery_summary(qb['gallery']))
        .replace('{{ PHOTO_GRID }}', gallery_markup)
        .replace('{{ GALLERY_JSON }}', gallery_json))

    qb_out = os.path.join(QUICK_BUILDS_DIR, qb['slug'], 'index.html')
    atomic_write(qb_out, compact_html(rendered_qb))
    print(f"Rendered quick-builds/{qb['slug']}/index.html ({len(qb['gallery'])} media items)")
    return rendered_qb


def render_home_page(major_builds, quick_builds, home_tmpl=None, build_id=None, major_nav=None, quick_nav=None):
    if home_tmpl is None:
        home_tmpl = load_template('home.html')
    if build_id is None:
        build_id = os.environ.get('BUILD_ID') or str(int(datetime.now().timestamp()))

    major_cards_html = []
    for b in major_builds:
        b_title = escape(b['title'])
        cover_base = os.path.splitext(b['cover_image'])[0] if b.get('cover_image') else ''
        thumb_src = f"/major-builds/{b['slug']}/thumbs/{b['cover_image']}" if b.get('cover_image') else ''
        thumb_webp_src = f"/major-builds/{b['slug']}/thumbs/{cover_base}.webp" if cover_base else ''
        tags_html = ''.join(f'<span class="tech-tag">{escape(tag)}</span>' for tag in b['tags'])
        if thumb_webp_src:
            picture_html = f'''<picture>
              <source type="image/webp" srcset="{escape(quote(thumb_webp_src, safe='/'), quote=True)}">
              <img src="{thumb_src}" alt="{b_title}" loading="lazy">
            </picture>'''
        else:
            picture_html = f'<img src="{thumb_src}" alt="{b_title}" loading="lazy">'
        major_cards_html.append(f'''
      <a href="/major-builds/{b['slug']}/" class="major-build-card-link" data-project-slug="{b['slug']}">
        <div class="major-build-card">
          <div class="grid-card-media">
            <div class="card-media-backdrop" style="background-image: url('{thumb_src}');"></div>
            {picture_html}
            <div class="media-badges" style="justify-content: flex-end;">
              <span class="media-badge count-badge">{gallery_summary(b['gallery'])}</span>
            </div>
          </div>
          <div class="grid-card-body">
            <div class="grid-card-header">
              <h3 class="grid-card-title">{b_title}</h3>
              <span class="grid-card-arrow">&rarr;</span>
            </div>
            <p class="grid-card-subtitle">{escape(b['subtitle'])}</p>
            <div class="grid-card-tags">
              {tags_html}
            </div>
          </div>
        </div>
      </a>''')

    quick_cards_html = []
    for qb in quick_builds:
        qb_title = escape(qb['title'])
        tags_html = ''.join(f'<span class="tech-tag">{escape(tag)}</span>' for tag in qb['tags'])
        cover_base = os.path.splitext(qb['cover_image'])[0] if qb.get('cover_image') else ''
        thumb_src = f"/quick-builds/{qb['slug']}/thumbs/{qb['cover_image']}" if qb.get('cover_image') else ''
        thumb_webp_src = f"/quick-builds/{qb['slug']}/thumbs/{cover_base}.webp" if cover_base else ''
        if thumb_src:
            if thumb_webp_src:
                picture_html = f'''<picture>
              <source type="image/webp" srcset="{escape(quote(thumb_webp_src, safe='/'), quote=True)}">
              <img src="{thumb_src}" alt="{qb_title}" loading="lazy">
            </picture>'''
            else:
                picture_html = f'<img src="{thumb_src}" alt="{qb_title}" loading="lazy">'
            media_markup = f'''
          <div class="grid-card-media">
            <div class="card-media-backdrop" style="background-image: url('{thumb_src}');"></div>
            {picture_html}
            <div class="media-badges" style="justify-content: flex-end;">
              <span class="media-badge count-badge">{gallery_summary(qb['gallery'])}</span>
            </div>
          </div>'''
        else:
            media_markup = '''
          <div class="grid-card-media">
            <div class="quick-card-placeholder">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"></path><polyline points="3.27 6.96 12 12.01 20.73 6.96"></polyline><line x1="12" y1="22.08" x2="12" y2="12"></line></svg>
              <span class="quick-placeholder-label">3D Print / CAD Build</span>
            </div>
          </div>'''

        quick_cards_html.append(f'''
      <a href="/quick-builds/{qb['slug']}/" class="major-build-card-link" data-project-slug="{qb['slug']}">
        <div class="major-build-card">
          {media_markup}
          <div class="grid-card-body">
            <div class="grid-card-header">
              <h3 class="grid-card-title">{qb_title}</h3>
              <span class="grid-card-arrow">&rarr;</span>
            </div>
            <p class="grid-card-subtitle">{escape(qb['subtitle'])}</p>
            <div class="grid-card-tags">
              {tags_html}
            </div>
          </div>
        </div>
      </a>''')

    rendered_home = apply_site_config(home_tmpl
        .replace('{{ NAV_LINKS }}', render_nav('home', '', major_nav, quick_nav))
        .replace('{{ BUILD_ID }}', build_id)
        .replace('{{ SITE_URL }}', SITE_URL)
        .replace('{{ ANALYTICS_SNIPPET }}', analytics_snippet())
        .replace('{{ MAJOR_BUILD_COUNT }}', f"{len(major_builds)} {'Build' if len(major_builds) == 1 else 'Builds'}")
        .replace('{{ MAJOR_BUILD_CARDS }}', '\n'.join(major_cards_html))
        .replace('{{ QUICK_BUILD_COUNT }}', f"{len(quick_builds)} {'Build' if len(quick_builds) == 1 else 'Builds'}")
        .replace('{{ QUICK_BUILD_CARDS }}', '\n'.join(quick_cards_html)))

    atomic_write(os.path.join(BASE_DIR, 'index.html'), compact_html(rendered_home))
    print("Rendered root index.html")
    return rendered_home


def render_single_build_page(slug, site_root=None):
    """
    Renders a single major or quick build page and writes its index.html atomically.
    Executes in <10ms for instant feedback during local editing.
    """
    if site_root:
        set_base_dir(site_root)

    major_dir = os.path.join(MAJOR_BUILDS_DIR, slug)
    quick_dir = os.path.join(QUICK_BUILDS_DIR, slug)

    if os.path.isdir(major_dir):
        b = process_build_dir(MAJOR_BUILDS_DIR, slug, '/major-builds')
        render_major_build_page(b)
        return 'major'
    elif os.path.isdir(quick_dir):
        qb = process_build_dir(QUICK_BUILDS_DIR, slug, '/quick-builds')
        render_quick_build_page(qb)
        return 'quick'
    else:
        raise ValueError(f"Build directory not found for slug '{slug}'")


def render_all_html_pages(site_root=None):
    """Render all HTML pages (home, major builds, quick builds) and sitemap."""
    if site_root:
        set_base_dir(site_root)
    sync_builds()


def sync_builds():
    if not os.path.exists(MAJOR_BUILDS_DIR):
        print(f"Major builds directory not found: {MAJOR_BUILDS_DIR}")
        return

    home_tmpl = load_template('home.html')
    build_page_tmpl = load_template('build_page.html')

    # Collect Major Builds
    major_slugs = [d for d in os.listdir(MAJOR_BUILDS_DIR) 
                   if os.path.isfile(os.path.join(MAJOR_BUILDS_DIR, d, 'build.json')) and not d.startswith('.')]
    major_builds = [process_build_dir(MAJOR_BUILDS_DIR, s, '/major-builds') for s in major_slugs]
    major_builds = order_projects(major_builds, 'major-builds')

    # Collect Quick Builds
    quick_builds = []
    if os.path.exists(QUICK_BUILDS_DIR):
        quick_slugs = [d for d in os.listdir(QUICK_BUILDS_DIR)
                       if os.path.isfile(os.path.join(QUICK_BUILDS_DIR, d, 'build.json')) and not d.startswith('.')]
        quick_builds = [process_build_dir(QUICK_BUILDS_DIR, s, '/quick-builds') for s in quick_slugs]
        quick_builds = order_projects(quick_builds, 'quick-builds')

    major_nav, quick_nav = get_all_build_nav_items()
    build_id = os.environ.get('BUILD_ID') or str(int(datetime.now().timestamp()))

    # 1. Render Homepage
    render_home_page(major_builds, quick_builds, home_tmpl, build_id, major_nav, quick_nav)

    # 2. Render Major Build Pages
    for b in major_builds:
        render_major_build_page(b, build_page_tmpl, build_id, major_nav, quick_nav)

    # 3. Render Quick Build Pages
    for qb in quick_builds:
        render_quick_build_page(qb, build_page_tmpl, build_id, major_nav, quick_nav)

    # 4. Generate sitemap.xml and robots.txt
    generate_sitemap(major_builds, quick_builds)
    generate_robots()
    generate_rss()


def generate_rss(feed_base_url=None):
    """Generate a deterministic RSS feed without reprocessing project media."""
    base_url = (feed_base_url or os.environ.get('FEED_BASE_URL') or SITE_URL).rstrip('/')
    atom_ns = 'http://www.w3.org/2005/Atom'
    ET.register_namespace('atom', atom_ns)
    root = ET.Element('rss', version='2.0')
    channel = ET.SubElement(root, 'channel')
    author = get_site_config('author_name', 'Author Name')
    ET.SubElement(channel, 'title').text = f'{author} — Builds'
    ET.SubElement(channel, 'link').text = f'{base_url}/'
    ET.SubElement(channel, 'description').text = f'New projects and builds by {author}.'
    ET.SubElement(channel, 'language').text = 'en'
    ET.SubElement(channel, f'{{{atom_ns}}}link', {
        'href': f'{base_url}/feed.xml', 'rel': 'self', 'type': 'application/rss+xml',
    })

    entries = []
    for build_type in ('major-builds', 'quick-builds'):
        for config_path in sorted(Path(BASE_DIR, build_type).glob('*/build.json')):
            slug = config_path.parent.name
            if slug.startswith('.'):
                continue
            validate_build_slug(slug)
            config = json.loads(config_path.read_text(encoding='utf-8'))
            validate_build_config(config, slug)
            if 'published_date' not in config:
                raise ValueError(f"[{slug}] Add 'published_date' (YYYY-MM-DD) for the RSS feed.")
            published = datetime.strptime(config['published_date'], '%Y-%m-%d').replace(tzinfo=UTC)
            entries.append((published, build_type, slug, config, config_path.parent))

    entries.sort(key=lambda entry: (-entry[0].timestamp(), entry[1], entry[2]))
    for published, build_type, slug, config, project_dir in entries:
        path = f'/{build_type}/{slug}/'
        url = base_url + path
        item = ET.SubElement(channel, 'item')
        ET.SubElement(item, 'title').text = config.get('title', slug)
        ET.SubElement(item, 'link').text = url
        # Independent of preview/production origin and edits to project metadata.
        ET.SubElement(item, 'guid', isPermaLink='false').text = f'urn:project:{build_type}:{slug}'
        ET.SubElement(item, 'pubDate').text = format_datetime(published, usegmt=True)
        ET.SubElement(item, 'category').text = 'Major Builds' if build_type == 'major-builds' else 'Quick Builds'
        images = [p.name for p in (project_dir / 'media').iterdir()
                  if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS]
        indexes = config.get('photos', {})

        def image_key(filename, indexes=indexes):
            if filename in indexes:
                return (0, indexes[filename], filename)
            date = parse_media_datetime(filename)
            return (1, date or datetime.max, filename)

        cover = config.get('cover_image') or (sorted(images, key=image_key)[-1] if images else '')
        content = []
        if cover:
            image_url = base_url + path + 'thumbs/' + quote(cover)
            content.append(f'<p><img src="{escape(image_url, quote=True)}" alt="{escape(config.get("title", slug), quote=True)}"></p>')
        summary = config.get('subtitle') or config.get('description', '')
        if summary:
            content.append(f'<p>{escape(summary)}</p>')
        content.append(f'<p><a href="{escape(url, quote=True)}">View the build →</a></p>')
        ET.SubElement(item, 'description').text = ''.join(content)
    ET.indent(root, space='  ')
    xml = ET.tostring(root, encoding='unicode', xml_declaration=True)
    atomic_write(os.path.join(BASE_DIR, 'feed.xml'), xml + '\n')
    print(f'Generated feed.xml ({len(entries)} projects)')


def generate_sitemap(major_builds, quick_builds):
    last_modified = os.environ.get('SITE_LASTMOD') or datetime.now().strftime('%Y-%m-%d')
    urls = [
        (f'{SITE_URL}/', '1.0', 'weekly'),
    ]
    for b in major_builds:
        urls.append((f"{SITE_URL}/major-builds/{b['slug']}/", '0.8', 'monthly'))
    for qb in quick_builds:
        urls.append((f"{SITE_URL}/quick-builds/{qb['slug']}/", '0.6', 'monthly'))

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    ]
    for loc, priority, changefreq in urls:
        lines.append('  <url>')
        lines.append(f'    <loc>{loc}</loc>')
        lines.append(f'    <lastmod>{last_modified}</lastmod>')
        lines.append(f'    <changefreq>{changefreq}</changefreq>')
        lines.append(f'    <priority>{priority}</priority>')
        lines.append('  </url>')
    lines.append('</urlset>')

    sitemap_path = os.path.join(BASE_DIR, 'sitemap.xml')
    atomic_write(sitemap_path, '\n'.join(lines) + '\n')
    print("Generated sitemap.xml")


def generate_robots():
    content = f'''User-agent: *
Allow: /

Sitemap: {SITE_URL}/sitemap.xml
'''
    robots_path = os.path.join(BASE_DIR, 'robots.txt')
    atomic_write(robots_path, content)
    print("Generated robots.txt")


if __name__ == '__main__':
    sync_builds()

