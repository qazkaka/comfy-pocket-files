# SPDX-License-Identifier: GPL-3.0-or-later
"""Comfy Pocket Files: lists and deletes files in ComfyUI's input/output folders for the Comfy Pocket iOS app.

Install: clone or copy this folder into ComfyUI's `custom_nodes` folder and restart ComfyUI.
It adds HTTP routes only (no nodes):

  GET  /pocket/files/info                     -> {"name": "comfy-pocket-files", "version": 1, "delete": false}
  GET  /pocket/files?type=output&limit=2000   -> {"files": [{filename, subfolder, type, size, modified}], "total": n, "delete": false}
  POST /pocket/files/delete  {"files": [{filename, subfolder, type}]}
                                              -> {"deleted": [...], "missing": [...], "failed": [{..., "error"}]}
  GET  /pocket/files/thumb?filename=a.png&subfolder=&type=output&size=400
                                              -> a small WebP (or JPEG) of an image or a video's first frame

Thumbnails are cached in ComfyUI's user folder (`user/comfy-pocket/thumbs`) and remade when the file changes.
Video frames need PyAV (`av`), which current ComfyUI already installs; without it, videos get no thumbnail.

Only media files directly inside the input/output folders (and their subfolders) are listed or deleted.
Paths that resolve outside those folders, including through symbolic links, are rejected.
These routes have the same access control as the rest of ComfyUI: anyone who can reach ComfyUI can use them.

Deleting is disabled by default. To allow it, create `config.json` next to this file with {"allow_delete": true}
(see config.example.json). The file is read on every request, so no restart is needed.
Alternatively, start ComfyUI with the environment variable COMFY_POCKET_ALLOW_DELETE=1.

Deleted files are moved to a `.trash` folder inside the input/output folder and removed for good after
`trash_days` days (default 7). Set "trash_days": 0 in config.json (or COMFY_POCKET_TRASH_DAYS=0) to delete at once.
/pocket/files/info also reports the free space of the output folder's disk, for the app's server status.
"""

import asyncio
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid

from aiohttp import web

import folder_paths
from server import PromptServer

VERSION = 4
SENSOR_CACHE_SECONDS = 2.0
TRASH_FOLDER = ".trash"
DEFAULT_TRASH_DAYS = 7
MAX_LIMIT = 10000
MAX_DELETE = 500
THUMB_DEFAULT = 400
THUMB_MIN, THUMB_MAX = 64, 1024
THUMB_CACHE_FILES = 4000
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".heic"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".webm", ".m4v", ".mkv"}
MEDIA_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".heic",
    ".mp4", ".mov", ".webm", ".m4v", ".mkv",
    ".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac",
}


CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")


def _config():
    """Read on every request so a config change applies without restarting ComfyUI."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as handle:
            config = json.load(handle)
        return config if isinstance(config, dict) else {}
    except (OSError, ValueError):
        return {}


def _delete_allowed():
    if os.environ.get("COMFY_POCKET_ALLOW_DELETE", "").strip().lower() in ("1", "true", "yes"):
        return True
    return _config().get("allow_delete") is True


def _trash_days():
    """Days deleted files stay in .trash; 0 deletes at once."""
    value = os.environ.get("COMFY_POCKET_TRASH_DAYS", "").strip() or _config().get("trash_days", DEFAULT_TRASH_DAYS)
    try:
        return max(0, min(365, int(value)))
    except (TypeError, ValueError):
        return DEFAULT_TRASH_DAYS


def _disk(root):
    try:
        usage = shutil.disk_usage(root)
        return {"free": usage.free, "total": usage.total}
    except OSError:
        return None


# region Sensors

def _number(text):
    """A reading from a vendor tool, or None for "[N/A]", "N/A" and other non-numbers."""
    try:
        value = float(str(text).strip().split()[0])
    except (TypeError, ValueError, IndexError):
        return None
    return value if value == value else None  # NaN


def _run(command, timeout=3):
    """Runs a vendor tool and returns its output, or None when it is missing, fails or hangs."""
    try:
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, creationflags=flags)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def _nvidia_gpus():
    """NVIDIA GPUs through nvidia-smi, which comes with the driver on Windows, Linux and WSL."""
    out = _run(["nvidia-smi", "--query-gpu=index,name,temperature.gpu,utilization.gpu,power.draw,power.limit,fan.speed",
                "--format=csv,noheader,nounits"])
    gpus = []
    for line in (out or "").splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 7:
            continue
        gpus.append({"index": int(_number(parts[0]) or 0), "name": parts[1], "temperature": _number(parts[2]),
                     "utilization": _number(parts[3]), "power": _number(parts[4]), "power_limit": _number(parts[5]),
                     "fan": _number(parts[6])})
    return gpus


def _amd_gpus():
    """AMD GPUs through rocm-smi (Linux)."""
    out = _run(["rocm-smi", "--showtemp", "--showuse", "--showpower", "--showproductname", "--json"])
    try:
        cards = json.loads(out) if out else {}
    except ValueError:
        return []
    gpus = []
    for index, (card, values) in enumerate(sorted(cards.items())):
        if not card.startswith("card") or not isinstance(values, dict):
            continue

        def find(*words):
            for key, value in values.items():
                if all(word in key.lower() for word in words):
                    return _number(value)
            return None

        name = values.get("Card series") or values.get("Card Series") or values.get("Card model") or card
        gpus.append({"index": index, "name": str(name), "temperature": find("temperature", "edge") or find("temperature"),
                     "utilization": find("gpu use"), "power": find("power", "(w)"), "power_limit": None, "fan": None})
    return gpus


# Sensor chips that report the CPU package, most specific first (Intel, AMD, ARM boards, generic ACPI).
CPU_CHIPS = ("coretemp", "k10temp", "zenpower", "cpu_thermal", "cpu-thermal", "soc_thermal", "acpitz")
CPU_LABELS = ("package id 0", "tctl", "tdie", "tccd1")


def _cpu_temperature():
    """The CPU package temperature where the OS exposes it (Linux). Windows, WSL and macOS do not, so this is None there."""
    try:
        import psutil
        readings = psutil.sensors_temperatures() if hasattr(psutil, "sensors_temperatures") else {}
    except Exception:
        return None
    for chip in CPU_CHIPS:
        entries = readings.get(chip) or []
        for label in CPU_LABELS:
            for entry in entries:
                if (entry.label or "").lower() == label and entry.current:
                    return float(entry.current)
        values = [entry.current for entry in entries if entry.current]
        if values:
            return float(max(values))
    return None


_sensor_cache = {"time": 0.0, "value": None}
_sensor_lock = threading.Lock()


def _sensors():
    with _sensor_lock:
        if _sensor_cache["value"] is not None and time.monotonic() - _sensor_cache["time"] < SENSOR_CACHE_SECONDS:
            return _sensor_cache["value"]
    value = {"gpus": _nvidia_gpus() or _amd_gpus(), "cpu": {"temperature": _cpu_temperature()}}
    with _sensor_lock:
        _sensor_cache.update(time=time.monotonic(), value=value)
    return value

# endregion


def _root(kind):
    if kind == "input":
        return os.path.realpath(folder_paths.get_input_directory())
    if kind == "output":
        return os.path.realpath(folder_paths.get_output_directory())
    return None


def _view_root(kind):
    """Thumbnails may also show ComfyUI's temp folder, where PreviewImage saves; listing and deleting may not."""
    if kind == "temp":
        return os.path.realpath(folder_paths.get_temp_directory())
    return _root(kind)


def _is_media(name):
    return not name.startswith(".") and os.path.splitext(name)[1].lower() in MEDIA_EXTENSIONS


def _scan(kind, root):
    entries = []
    for dirpath, dirnames, filenames in os.walk(root):  # does not follow directory symlinks
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        relative = os.path.relpath(dirpath, root)
        subfolder = "" if relative == "." else relative.replace(os.sep, "/")
        for name in filenames:
            if not _is_media(name):
                continue
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                continue
            try:
                stat = os.stat(path)
            except OSError:
                continue
            entries.append({"filename": name, "subfolder": subfolder, "type": kind,
                            "size": stat.st_size, "modified": stat.st_mtime})
    entries.sort(key=lambda entry: entry["modified"], reverse=True)
    return entries


def _resolve(root, subfolder, filename):
    if not isinstance(filename, str) or not isinstance(subfolder, str):
        return None
    if not filename or filename in (".", "..") or "/" in filename or "\\" in filename or "\0" in filename + subfolder:
        return None
    if os.path.isabs(subfolder):
        return None
    target = os.path.realpath(os.path.join(root, subfolder, filename))
    try:
        if os.path.commonpath([root, target]) != root or target == root:
            return None
    except ValueError:  # different drives on Windows
        return None
    return target


def _trash_root(root):
    """The .trash folder of an input/output folder, or None when it is not a plain folder inside it."""
    trash = os.path.join(root, TRASH_FOLDER)
    if os.path.islink(trash) or (os.path.exists(trash) and not os.path.isdir(trash)):
        return None
    return trash


def _purge_trash(root, days):
    """Removes trash batches older than `days`. Batch folders are named `<unix time>-<random>`."""
    trash = _trash_root(root)
    if trash is None or not os.path.isdir(trash):
        return
    limit = time.time() - days * 86400
    for entry in os.scandir(trash):
        try:
            created = int(entry.name.split("-", 1)[0])
        except ValueError:
            continue
        if created < limit and entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path, ignore_errors=True)


def _move_to_trash(root, path, batch):
    trash = _trash_root(root)
    if trash is None:
        raise OSError(f"{TRASH_FOLDER} is not a folder")
    relative = os.path.relpath(path, root)
    target = os.path.join(trash, batch, relative)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    shutil.move(path, target)


def _delete(items):
    result = {"deleted": [], "missing": [], "failed": []}
    days = _trash_days()
    batch = f"{int(time.time())}-{uuid.uuid4().hex[:6]}"
    roots = set()
    for item in items[:MAX_DELETE]:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        filename = item.get("filename", "")
        subfolder = item.get("subfolder", "") or ""
        key = {"filename": filename, "subfolder": subfolder, "type": kind}
        root = _root(kind)
        if root is None:
            result["failed"].append({**key, "error": "type must be input or output"})
            continue
        if not isinstance(filename, str) or not _is_media(filename):
            result["failed"].append({**key, "error": "not a media file"})
            continue
        path = _resolve(root, subfolder, filename)
        if path is None:
            result["failed"].append({**key, "error": "invalid path"})
            continue
        if not os.path.lexists(path):
            result["missing"].append(key)
            continue
        if not os.path.isfile(path):
            result["failed"].append({**key, "error": "not a file"})
            continue
        try:
            if days > 0:
                _move_to_trash(root, path, batch)
                roots.add(root)
            else:
                os.remove(path)
            result["deleted"].append(key)
        except OSError as error:
            result["failed"].append({**key, "error": str(error)})
    for root in roots:
        _purge_trash(root, days)
    result["trash_days"] = days
    return result


def _thumb_dir():
    try:
        base = folder_paths.get_user_directory()
    except AttributeError:  # older ComfyUI without a user folder
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "comfy-pocket", "thumbs")


_prune_lock = threading.Lock()


def _prune(folder):
    """Keeps the cache small: removes the least recently made thumbnails beyond THUMB_CACHE_FILES."""
    if not _prune_lock.acquire(blocking=False):
        return
    try:
        names = [entry for entry in os.scandir(folder) if entry.is_file()]
        if len(names) <= THUMB_CACHE_FILES:
            return
        names.sort(key=lambda entry: entry.stat().st_mtime)
        for entry in names[:len(names) - THUMB_CACHE_FILES * 9 // 10]:
            try:
                os.remove(entry.path)
            except OSError:
                pass
    except OSError:
        pass
    finally:
        _prune_lock.release()


def _video_frame(path):
    import av  # bundled with current ComfyUI; ImportError means no video thumbnails
    with av.open(path) as container:
        for frame in container.decode(video=0):
            return frame.to_image()
    return None


def _render_thumb(path, size):
    """Returns (bytes, content type) or None when the file cannot be decoded."""
    from PIL import Image, ImageOps

    ext = os.path.splitext(path)[1].lower()
    if ext in VIDEO_EXTENSIONS:
        try:
            image = _video_frame(path)
        except Exception:
            return None
        if image is None:
            return None
    else:
        try:
            image = Image.open(path)
            image.seek(0)  # first frame of an animation
            image = ImageOps.exif_transpose(image)
        except Exception:
            return None
    image.thumbnail((size, size), Image.LANCZOS)
    has_alpha = image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info)
    image = image.convert("RGBA" if has_alpha else "RGB")
    buffer = io.BytesIO()
    try:
        image.save(buffer, format="WEBP", quality=80, method=4)
        return buffer.getvalue(), "image/webp"
    except Exception:  # Pillow built without WebP
        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, format="JPEG", quality=80, optimize=True)
        return buffer.getvalue(), "image/jpeg"


def _thumbnail(path, size):
    stat = os.stat(path)
    key = hashlib.sha1(f"{path}|{stat.st_mtime_ns}|{stat.st_size}|{size}".encode("utf-8", "surrogatepass")).hexdigest()
    folder = _thumb_dir()
    for ext, content_type in ((".webp", "image/webp"), (".jpg", "image/jpeg")):
        cached = os.path.join(folder, key + ext)
        try:
            with open(cached, "rb") as handle:
                return handle.read(), content_type
        except OSError:
            pass
    rendered = _render_thumb(path, size)
    if rendered is None:
        return None
    data, content_type = rendered
    try:
        os.makedirs(folder, exist_ok=True)
        target = os.path.join(folder, key + (".webp" if content_type == "image/webp" else ".jpg"))
        temporary = f"{target}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(temporary, "wb") as handle:
            handle.write(data)
        os.replace(temporary, target)
        _prune(folder)
    except OSError:
        pass  # a read-only user folder only costs the cache
    return rendered


routes = PromptServer.instance.routes


@routes.get("/pocket/files/info")
async def pocket_files_info(request):
    output = _root("output")
    return web.json_response({"name": "comfy-pocket-files", "version": VERSION, "delete": _delete_allowed(),
                              "thumbnails": True, "sensors": True, "trash_days": _trash_days(), "disk": _disk(output)})


@routes.get("/pocket/files/sensors")
async def pocket_files_sensors(request):
    """GPU temperature, use and power, and the CPU temperature where the PC can report them. Missing readings are null."""
    return web.json_response(await asyncio.to_thread(_sensors))


@routes.get("/pocket/files")
async def pocket_files_list(request):
    kind = request.rel_url.query.get("type", "output")
    root = _root(kind)
    if root is None:
        return web.json_response({"error": "type must be input or output"}, status=400)
    try:
        limit = max(1, min(MAX_LIMIT, int(request.rel_url.query.get("limit", "2000"))))
    except ValueError:
        limit = 2000
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, _purge_trash, root, _trash_days())
    entries = await loop.run_in_executor(None, _scan, kind, root)
    return web.json_response({"files": entries[:limit], "total": len(entries), "delete": _delete_allowed()})


@routes.post("/pocket/files/delete")
async def pocket_files_delete(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    items = body.get("files") if isinstance(body, dict) else None
    if not isinstance(items, list):
        return web.json_response({"error": "files must be a list"}, status=400)
    if not _delete_allowed():
        failed = [{"filename": item.get("filename", ""), "subfolder": item.get("subfolder", ""), "type": item.get("type"),
                   "error": "deletion is disabled on this server"} for item in items[:MAX_DELETE] if isinstance(item, dict)]
        return web.json_response({"deleted": [], "missing": [], "failed": failed, "disabled": True})
    result = await asyncio.get_running_loop().run_in_executor(None, _delete, items)
    return web.json_response(result)


@routes.get("/pocket/files/thumb")
async def pocket_files_thumb(request):
    query = request.rel_url.query
    root = _view_root(query.get("type", "output"))
    if root is None:
        return web.json_response({"error": "type must be input, output or temp"}, status=400)
    filename = query.get("filename", "")
    ext = os.path.splitext(filename)[1].lower()
    if ext not in IMAGE_EXTENSIONS and ext not in VIDEO_EXTENSIONS:
        return web.json_response({"error": "not an image or video"}, status=415)
    path = _resolve(root, query.get("subfolder", ""), filename)
    if path is None:
        return web.json_response({"error": "invalid path"}, status=400)
    if not os.path.isfile(path):
        return web.json_response({"error": "file not found"}, status=404)
    try:
        size = max(THUMB_MIN, min(THUMB_MAX, int(query.get("size", THUMB_DEFAULT))))
    except ValueError:
        size = THUMB_DEFAULT
    try:
        result = await asyncio.get_running_loop().run_in_executor(None, _thumbnail, path, size)
    except OSError:
        result = None
    if result is None:
        return web.json_response({"error": "cannot make a thumbnail of this file"}, status=415)
    data, content_type = result
    return web.Response(body=data, content_type=content_type, headers={"Cache-Control": "private, max-age=86400"})


NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
