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
"""

import asyncio
import hashlib
import io
import json
import os
import threading

from aiohttp import web

import folder_paths
from server import PromptServer

VERSION = 2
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


def _delete_allowed():
    """Read on every request so a config change applies without restarting ComfyUI."""
    if os.environ.get("COMFY_POCKET_ALLOW_DELETE", "").strip().lower() in ("1", "true", "yes"):
        return True
    try:
        with open(CONFIG_PATH, encoding="utf-8") as handle:
            return json.load(handle).get("allow_delete") is True
    except (OSError, ValueError, AttributeError):
        return False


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


def _delete(items):
    result = {"deleted": [], "missing": [], "failed": []}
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
            os.remove(path)
            result["deleted"].append(key)
        except OSError as error:
            result["failed"].append({**key, "error": str(error)})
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
    return web.json_response({"name": "comfy-pocket-files", "version": VERSION, "delete": _delete_allowed(),
                              "thumbnails": True})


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
    entries = await asyncio.get_running_loop().run_in_executor(None, _scan, kind, root)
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
