# SPDX-License-Identifier: GPL-3.0-or-later
"""Comfy Pocket Files: lists and deletes files in ComfyUI's input/output folders for the Comfy Pocket iOS app.

Install: clone or copy this folder into ComfyUI's `custom_nodes` folder and restart ComfyUI.
It adds HTTP routes only (no nodes):

  GET  /pocket/files/info                     -> {"name": "comfy-pocket-files", "version": 1, "delete": false}
  GET  /pocket/files?type=output&limit=2000   -> {"files": [{filename, subfolder, type, size, modified}], "total": n, "delete": false}
  POST /pocket/files/delete  {"files": [{filename, subfolder, type}]}
                                              -> {"deleted": [...], "missing": [...], "failed": [{..., "error"}]}

Only media files directly inside the input/output folders (and their subfolders) are listed or deleted.
Paths that resolve outside those folders, including through symbolic links, are rejected.
These routes have the same access control as the rest of ComfyUI: anyone who can reach ComfyUI can use them.

Deleting is disabled by default. To allow it, create `config.json` next to this file with {"allow_delete": true}
(see config.example.json). The file is read on every request, so no restart is needed.
Alternatively, start ComfyUI with the environment variable COMFY_POCKET_ALLOW_DELETE=1.
"""

import asyncio
import json
import os

from aiohttp import web

import folder_paths
from server import PromptServer

VERSION = 1
MAX_LIMIT = 10000
MAX_DELETE = 500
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


routes = PromptServer.instance.routes


@routes.get("/pocket/files/info")
async def pocket_files_info(request):
    return web.json_response({"name": "comfy-pocket-files", "version": VERSION, "delete": _delete_allowed()})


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


NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
