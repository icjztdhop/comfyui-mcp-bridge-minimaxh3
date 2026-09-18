"""把"网络传入"的各种图片来源统一解析成 ComfyUI 的 IMAGE / MASK 张量。

支持的 source 写法（MCPImageInput 的 ``source`` 字段）：

* ``data:image/png;base64,iVBORw0K...``  —— data URI
* 裸 base64 字符串
* ``https://example.com/a.png``          —— 远程 URL
* ``C:/path/to/a.png`` / ``/path/to/a.png`` —— 绝对路径
* ``a.png``                              —— ComfyUI input 目录下的文件名
* ``sub/a.png [input]``                  —— ComfyUI 带标注的路径（/upload/image 返回的形式）

多行 = 批处理：每行一个来源，会拼成一个 batch（要求尺寸一致）。
以 ``#`` 开头的行视为注释。
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import urllib.parse
import urllib.request
from typing import List, Optional, Tuple

_DATA_URI = re.compile(r"^data:(?P<mime>[\w.+/-]*)?;base64,(?P<payload>.*)$", re.S)
_BARE_B64 = re.compile(r"^[A-Za-z0-9+/=\s]+$")

MAX_FETCH_BYTES = 128 * 1024 * 1024
FETCH_TIMEOUT = 60
ALLOWED_SCHEMES = ("http", "https")
USER_AGENT = "comfyui-mcp-bridge/1.0"


class MediaError(Exception):
    """图片来源无法解析。"""


# --------------------------------------------------------------------- helpers


def _folder_paths():
    try:
        import folder_paths  # type: ignore

        return folder_paths
    except Exception:
        return None


def get_input_dir() -> Optional[str]:
    fp = _folder_paths()
    if fp is None:
        return None
    try:
        return fp.get_input_directory()
    except Exception:
        return None


def list_input_images() -> List[str]:
    """列出 input 目录里的图片文件，供节点的 fallback 下拉框使用。"""
    input_dir = get_input_dir()
    if not input_dir or not os.path.isdir(input_dir):
        return []
    exts = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff")
    found: List[str] = []
    for root, _dirs, files in os.walk(input_dir):
        for name in files:
            if name.lower().endswith(exts):
                rel = os.path.relpath(os.path.join(root, name), input_dir)
                found.append(rel.replace(os.sep, "/"))
    return sorted(found)


def split_sources(source: Optional[str]) -> List[str]:
    """把多行 source 拆成来源列表。data URI 很长但不含换行，所以按行拆是安全的。"""
    if not source:
        return []
    parts: List[str] = []
    for line in str(source).splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts.append(line)
    return parts


def _strip_annotation(ref: str) -> Tuple[str, Optional[str]]:
    """``sub/a.png [input]`` -> ``("sub/a.png", "input")``"""
    match = re.match(r"^(?P<path>.*?)\s*\[(?P<kind>input|output|temp)\]$", ref)
    if match:
        return match.group("path"), match.group("kind")
    return ref, None


def _read_local(path: str) -> Optional[bytes]:
    try:
        if os.path.isfile(path):
            with open(path, "rb") as fh:
                return fh.read()
    except OSError:
        return None
    return None


def _resolve_comfy_path(ref: str) -> Optional[bytes]:
    """在 ComfyUI 的 input / output / temp 目录里找文件。"""
    path, kind = _strip_annotation(ref)
    fp = _folder_paths()
    dirs: List[str] = []
    if fp is not None:
        getters = {
            "input": "get_input_directory",
            "output": "get_output_directory",
            "temp": "get_temp_directory",
        }
        order = [kind] if kind else ["input", "output", "temp"]
        for key in order:
            getter = getters.get(key)
            if not getter:
                continue
            try:
                directory = getattr(fp, getter)()
                if directory:
                    dirs.append(directory)
            except Exception:
                continue

    for directory in dirs:
        candidate = os.path.normpath(os.path.join(directory, path))
        # 防目录穿越
        if not candidate.startswith(os.path.normpath(directory)):
            continue
        data = _read_local(candidate)
        if data is not None:
            return data
    return None


def _fetch_url(url: str) -> bytes:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ALLOWED_SCHEMES:
        raise MediaError(f"不支持的 URL 协议: {parsed.scheme}")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT) as response:
            data = response.read(MAX_FETCH_BYTES + 1)
    except Exception as exc:  # noqa: BLE001
        raise MediaError(f"拉取 URL 失败 {url}: {exc}") from exc
    if len(data) > MAX_FETCH_BYTES:
        raise MediaError(f"URL 内容超过 {MAX_FETCH_BYTES} 字节上限: {url}")
    return data


def _decode_b64(payload: str) -> bytes:
    cleaned = re.sub(r"\s+", "", payload)
    padding = (-len(cleaned)) % 4
    try:
        return base64.b64decode(cleaned + "=" * padding)
    except Exception as exc:  # noqa: BLE001
        raise MediaError(f"base64 解码失败: {exc}") from exc


def fetch_bytes(ref: str) -> Tuple[bytes, str]:
    """把单个来源解析成 ``(字节, 来源类型)``。"""
    ref = ref.strip()
    if not ref:
        raise MediaError("空来源")

    match = _DATA_URI.match(ref)
    if match:
        return _decode_b64(match.group("payload")), "data-uri"

    lowered = ref.lower()
    if lowered.startswith(("http://", "https://")):
        return _fetch_url(ref), "url"
    if lowered.startswith("file://"):
        path = urllib.request.url2pathname(urllib.parse.urlparse(ref).path)
        data = _read_local(path)
        if data is None:
            raise MediaError(f"file:// 路径不存在: {path}")
        return data, "file-uri"

    # 绝对/相对本地路径
    data = _read_local(ref)
    if data is not None:
        return data, "path"

    # ComfyUI input/output/temp 目录
    data = _resolve_comfy_path(ref)
    if data is not None:
        return data, "comfy-dir"

    # 裸 base64（放最后，避免把文件名误判成 base64）
    if len(ref) >= 64 and _BARE_B64.match(ref):
        return _decode_b64(ref), "base64"

    raise MediaError(
        f"无法解析图片来源: {ref[:120]!r}"
        "（支持 data URI / http(s) URL / 本地路径 / input 目录文件名 / base64）"
    )


# ------------------------------------------------------------------- decoding


def decode_frames(data: bytes):
    """解码成 ``[(rgb_ndarray, alpha_ndarray|None), ...]``，支持多帧图。"""
    import numpy as np
    from PIL import Image, ImageOps, ImageSequence

    import io as _io

    try:
        image = Image.open(_io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001
        raise MediaError(f"无法识别的图片数据: {exc}") from exc

    frames = []
    for frame in ImageSequence.Iterator(image):
        try:
            frame = ImageOps.exif_transpose(frame)
        except Exception:
            pass
        alpha = None
        if frame.mode in ("RGBA", "LA") or (
            frame.mode == "P" and "transparency" in frame.info
        ):
            converted = frame.convert("RGBA")
            alpha = np.array(converted.getchannel("A")).astype(np.float32) / 255.0
            rgb = np.array(converted.convert("RGB")).astype(np.float32) / 255.0
        else:
            rgb = np.array(frame.convert("RGB")).astype(np.float32) / 255.0
        frames.append((rgb, alpha))
        if len(frames) >= 512:
            break
    if not frames:
        raise MediaError("图片里没有可解码的帧")
    return frames


def load_images(source: Optional[str], fallback: Optional[str] = None):
    """解析 source（失败或为空时用 fallback），返回 ``(IMAGE, MASK)`` 张量。"""
    import numpy as np
    import torch

    refs = split_sources(source)
    origin = "source"
    if not refs and fallback:
        refs = split_sources(fallback)
        origin = "fallback"
    if not refs:
        raise MediaError(
            "没有可用的图片：source 为空且未设置 fallback。"
            "请通过 MCP 传入该端口，或在节点上选一张兜底图。"
        )

    rgb_frames = []
    alpha_frames = []
    for ref in refs:
        data, _kind = fetch_bytes(ref)
        for rgb, alpha in decode_frames(data):
            rgb_frames.append(rgb)
            alpha_frames.append(alpha)

    base_shape = rgb_frames[0].shape
    for index, frame in enumerate(rgb_frames):
        if frame.shape != base_shape:
            raise MediaError(
                f"批处理要求所有图片尺寸一致：第 1 张是 {base_shape[1]}x{base_shape[0]}，"
                f"第 {index + 1} 张是 {frame.shape[1]}x{frame.shape[0]}"
                f"（来源 origin={origin}）"
            )

    image = torch.from_numpy(np.stack(rgb_frames, axis=0))

    height, width = base_shape[0], base_shape[1]
    masks = []
    for alpha in alpha_frames:
        if alpha is None:
            masks.append(np.zeros((height, width), dtype=np.float32))
        else:
            masks.append(1.0 - alpha)
    mask = torch.from_numpy(np.stack(masks, axis=0))

    return image, mask


def source_fingerprint(source: Optional[str], fallback: Optional[str] = None) -> str:
    """给 IS_CHANGED 用的指纹：本地文件带上 mtime，其它按内容标识哈希。"""
    refs = split_sources(source) or split_sources(fallback)
    hasher = hashlib.sha256()
    if not refs:
        return "empty"
    for ref in refs:
        hasher.update(ref.encode("utf-8", "replace"))
        path_candidates = [ref]
        stripped, _kind = _strip_annotation(ref)
        input_dir = get_input_dir()
        if input_dir:
            path_candidates.append(os.path.join(input_dir, stripped))
        for candidate in path_candidates:
            try:
                if os.path.isfile(candidate):
                    stat = os.stat(candidate)
                    hasher.update(f"|{stat.st_mtime_ns}:{stat.st_size}".encode())
                    break
            except OSError:
                continue
    return hasher.hexdigest()


# -------------------------------------------------------------------- writing


def save_to_input_dir(
    data: bytes, filename: str, subfolder: str = "mcp_inputs"
) -> Tuple[str, str]:
    """把上传来的图片写进 ComfyUI input 目录，返回 ``(相对路径, 绝对路径)``。"""
    input_dir = get_input_dir()
    if not input_dir:
        raise MediaError("拿不到 ComfyUI input 目录（不在 ComfyUI 进程内？）")

    safe_name = os.path.basename(filename) or "upload.png"
    safe_name = re.sub(r"[^\w.\-]", "_", safe_name)
    safe_sub = re.sub(r"[^\w/\-]", "_", subfolder).strip("/")

    target_dir = os.path.join(input_dir, safe_sub) if safe_sub else input_dir
    os.makedirs(target_dir, exist_ok=True)

    stem, ext = os.path.splitext(safe_name)
    if not ext:
        ext = ".png"
    digest = hashlib.sha1(data).hexdigest()[:10]
    final_name = f"{stem}_{digest}{ext}"
    abs_path = os.path.join(target_dir, final_name)
    if not os.path.exists(abs_path):
        with open(abs_path, "wb") as fh:
            fh.write(data)

    rel = f"{safe_sub}/{final_name}" if safe_sub else final_name
    return rel, abs_path
