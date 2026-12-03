# Comfy Pocket Files

A companion custom node for the **Comfy Pocket** iOS app.
It lets the app list, and optionally delete, files in ComfyUI's `input` and `output` folders,
and serves small thumbnails so the app's file lists load quickly over slow connections.

- Adds HTTP routes only. It does not add any nodes to the graph.
- No extra Python packages are required. Video thumbnails use PyAV (`av`), which current ComfyUI already installs.
- Deleting files is **disabled by default**.

Without this node, Comfy Pocket can still show outputs from ComfyUI's history and images listed by the `LoadImage` node.
This node adds the full contents of the folders (newest first, including subfolders) and deletion.

## Installation

### ComfyUI Manager

Search for **Comfy Pocket Files** in ComfyUI Manager, install it, and restart ComfyUI.

### Manual

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/qazkaka/comfy-pocket-files.git
```

Restart ComfyUI. You can also download the ZIP and put the extracted folder in `custom_nodes`.

### Set up the app

In Comfy Pocket, open the server → ⋯ → **ファイル管理** (File management) and choose **Comfy Pocket拡張ノード** (extension node) under **取得方法** (Access).
The app checks for the node and shows **検出しました** (Detected) when it is found.

## Allowing deletion

Deleting is off until you turn it on. To allow it, copy `config.example.json` to `config.json` in this folder and set:

```json
{
  "allow_delete": true
}
```

The file is read on every request, so no restart is needed.
Alternatively, start ComfyUI with the environment variable `COMFY_POCKET_ALLOW_DELETE=1`.

### Trash

Deleted files are not removed at once. They are moved to a `.trash` folder inside the `input` or `output` folder
(keeping their subfolders, grouped by deletion) and removed for good after **7 days**.
To restore a file, move it back from `.trash` on the PC. The app does not list `.trash`.

Change the number of days with `"trash_days"` in `config.json` (or the environment variable `COMFY_POCKET_TRASH_DAYS`).
`0` deletes files at once, as before.

```json
{
  "allow_delete": true,
  "trash_days": 7
}
```

`config.json` is ignored by git, so updating the node keeps your setting.

## Temperatures

The app's server status screen shows temperatures from `/pocket/files/sensors`:

- NVIDIA GPUs: read with `nvidia-smi`, which comes with the driver (Windows, Linux and WSL).
- AMD GPUs: read with `rocm-smi` on Linux.
- CPU: read with psutil on Linux. Windows, WSL and macOS do not expose the CPU temperature this way, so it is not shown there.

Readings are cached for two seconds. Nothing extra is installed or started for this.

## Routes

| Method | Path | Description |
|---|---|---|
| GET | `/pocket/files/info` | Name, version, whether deletion is allowed, trash days, and free disk space of the output folder |
| GET | `/pocket/files/sensors` | GPU temperature, use, power and fan, and the CPU temperature, where the PC can report them (1.3 or later) |
| GET | `/pocket/files?type=input\|output&limit=2000` | Media files, newest first, including subfolders (max 10000) |
| POST | `/pocket/files/delete` | Moves the given files to `.trash` (or deletes them when `trash_days` is 0; max 500 per request) |
| GET | `/pocket/files/thumb?filename=…&subfolder=…&type=input\|output\|temp&size=400` | A small WebP of an image, or of a video's first frame (size 64–1024) |

Thumbnails are cached in ComfyUI's `user/comfy-pocket/thumbs` folder (up to about 4000 files) and remade when the original changes.
You can delete that folder at any time.

Only image, video, and audio files inside the `input` and `output` folders are listed or deleted.
Paths that resolve outside those folders, including through symbolic links, are rejected.

## Security

These routes use the same access control as ComfyUI itself: **anyone who can reach your ComfyUI can list your files, and can delete them if deletion is allowed.**
Keep ComfyUI on your LAN or a VPN such as Tailscale. If you expose it to the internet, put it behind a reverse proxy with authentication.

## License

GPL-3.0-or-later. This node imports ComfyUI modules (GPL-3.0), so it is distributed under the same terms. See [LICENSE](LICENSE).

Comfy Pocket is an unofficial client for ComfyUI and is not affiliated with the ComfyUI developers.
