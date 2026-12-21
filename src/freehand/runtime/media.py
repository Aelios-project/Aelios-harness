"""Local image intake, bounded preprocessing, media keys, and pic-summary folding.

Images are content-addressed by their original bytes under $FREEHAND_HOME/media. A
32-hex key stays stable whether the model opens a path again or reopens the key.
Only the prepared copy is sent to a model; the original never enters a transcript.

Standard library only, Python 3.9+. Resizing uses macOS sips, then ImageMagick, then
Pillow where the interfaces installed it for their own attachment optimisation
(Python 3.11+); it is imported only then. Tests can inject a resizer and stay portable.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, Callable, Optional

MAX_EDGE = 1568
SEND_MAX_BYTES = 3_932_160          # 3.75 MiB; base64 is at most 5 MiB
SOURCE_MAX_BYTES = 20_000_000
PICTURE_MAX_EDGE = MAX_EDGE
PICTURE_SEND_BYTES = SEND_MAX_BYTES
KEY_RE = re.compile(r"^[a-f0-9]{32}$")
DATA_URL = re.compile(r"^data:(image/(?:png|jpeg|gif|webp));base64,(.*)$", re.S)
EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}


def freehand_home() -> Path:
    return Path(os.environ.get("FREEHAND_HOME") or (Path.home() / ".freehand"))


class MediaError(ValueError):
    """An image cannot safely be prepared or reopened."""


def image_mime(data: bytes) -> str:
    """Sniff a supported image by its bytes, never by a filename or claimed MIME."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def image_dimensions(data: bytes) -> tuple[int, int]:
    """(width, height) from a PNG/JPEG/GIF/WebP header, or (0, 0) when unknown."""
    mime = image_mime(data)
    if mime == "image/png" and len(data) >= 24:
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if mime == "image/gif" and len(data) >= 10:
        return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    if mime == "image/webp":
        return _webp_dimensions(data)
    if mime == "image/jpeg":
        return _jpeg_dimensions(data)
    return 0, 0


def _webp_dimensions(data: bytes) -> tuple[int, int]:
    if len(data) < 30:
        return 0, 0
    kind = data[12:16]
    if kind == b"VP8X" and len(data) >= 30:
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
        return width, height
    if kind == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
        return int.from_bytes(data[26:28], "little") & 0x3FFF, int.from_bytes(data[28:30], "little") & 0x3FFF
    if kind == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    return 0, 0


def _jpeg_dimensions(data: bytes) -> tuple[int, int]:
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        while i < len(data) and data[i] == 0xFF:
            i += 1
        if i >= len(data):
            break
        marker = data[i]
        i += 1
        if marker in (0x01, 0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            continue
        if i + 2 > len(data):
            break
        length = int.from_bytes(data[i:i + 2], "big")
        if length < 2 or i + length > len(data):
            break
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if i + 7 <= len(data):
                height = int.from_bytes(data[i + 3:i + 5], "big")
                width = int.from_bytes(data[i + 5:i + 7], "big")
                return width, height
        i += length
    return 0, 0


def key_for(data: bytes) -> str:
    """A stable 32-hex key for the original bytes."""
    return hashlib.sha256(data).hexdigest()[:32]


def data_url(mime: str, data: bytes) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def image_part(data: bytes) -> Optional[dict[str, Any]]:
    """A Responses-style input_image part, or None when the bytes are not an image."""
    mime = image_mime(data)
    if not mime:
        return None
    return {"type": "input_image", "image_url": data_url(mime, data), "detail": "auto"}


@dataclass(frozen=True)
class PreparedImage:
    key: str
    mime_type: str
    data: bytes
    width: int
    height: int
    original_path: Path
    metadata_path: Path
    resized: bool

    @property
    def data_url(self) -> str:
        return data_url(self.mime_type, self.data)

    def part(self) -> dict[str, Any]:
        return {"type": "input_image", "image_url": self.data_url, "detail": "auto"}

    def attachment(self, number: int) -> dict[str, Any]:
        """Canonical image data passed to provider.tool_result, never serialized as-is."""
        return {"key": self.key, "mime_type": self.mime_type, "data": self.data, "number": number}


class MediaStore:
    """Originals and their small JSON sidecars, content-addressed under one home."""

    def __init__(self, root: Optional[Path] = None, shrinker: Optional[Callable[[bytes, int, int], bytes]] = None,
                 resizer: Optional[Callable[[bytes, int, int], bytes]] = None) -> None:
        self.root = Path(root) if root is not None else freehand_home() / "media"
        self.shrinker = shrinker or resizer

    def _paths(self, key: str, mime: str) -> tuple[Path, Path]:
        return self.root / f"{key}.{EXTENSIONS[mime]}", self.root / f"{key}.json"

    def put(self, data: bytes, name: Optional[str] = None) -> dict[str, Any]:
        mime = image_mime(data)
        if not mime:
            raise MediaError("not a supported image (expected PNG, JPEG, GIF, or WebP bytes)")
        if len(data) > SOURCE_MAX_BYTES:
            raise MediaError(f"image is {len(data):,} bytes; the source limit is {SOURCE_MAX_BYTES:,} bytes")
        width, height = image_dimensions(data)
        key = key_for(data)
        original, metadata = self._paths(key, mime)
        if original.exists() and metadata.exists():
            try:
                saved = json.loads(metadata.read_text(encoding="utf-8"))
                if saved.get("key") == key and saved.get("mime_type") == mime:
                    return saved
            except (OSError, ValueError):
                pass
        self.root.mkdir(parents=True, exist_ok=True)
        if not original.exists():
            self._write_if_absent(original, data)
        meta = {"key": key, "mime_type": mime, "bytes": len(data), "width": width, "height": height,
                "name": str(name or ""), "file": original.name}
        if not metadata.exists():
            self._write_if_absent(metadata, (json.dumps(meta, indent=1, ensure_ascii=False) + "\n").encode())
        return meta

    @staticmethod
    def _write_if_absent(path: Path, data: bytes) -> None:
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            try:
                os.link(tmp, path)
            except FileExistsError:
                pass
            except OSError:
                # Platforms without hard links (or filesystems that reject them) still get one atomic replace.
                if not path.exists():
                    os.replace(tmp, path)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass

    def prepare(self, data: bytes, name: Optional[str] = None,
                shrinker: Optional[Callable[[bytes, int, int], bytes]] = None,
                resizer: Optional[Callable[[bytes, int, int], bytes]] = None) -> PreparedImage:
        meta = self.put(data, name)
        width, height = int(meta.get("width") or 0), int(meta.get("height") or 0)
        needs_resize = (bool(width and height) and max(width, height) > MAX_EDGE) or len(data) > SEND_MAX_BYTES
        resized = False
        if needs_resize:
            resize = shrinker or resizer or self.shrinker or shrink_image
            try:
                small = resize(data, MAX_EDGE, SEND_MAX_BYTES)
            except MediaError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise MediaError(f"image resizing failed ({exc.__class__.__name__}: {exc})") from None
            if not isinstance(small, bytes) or not small:
                raise MediaError("image resizing produced no data")
            small_mime = image_mime(small)
            if not small_mime:
                raise MediaError("image resizing produced an unsupported image format")
            small_width, small_height = image_dimensions(small)
            if len(small) > SEND_MAX_BYTES:
                raise MediaError(f"image is still {len(small):,} bytes after resizing; "
                                 f"the send limit is {SEND_MAX_BYTES:,} bytes")
            if small_width and small_height and max(small_width, small_height) > MAX_EDGE:
                raise MediaError(f"image is still {small_width}x{small_height} after resizing; "
                                 f"the longest-edge limit is {MAX_EDGE}px")
            data, width, height, resized = small, small_width, small_height, True
        original, metadata = self._paths(str(meta["key"]), str(meta["mime_type"]))
        return PreparedImage(str(meta["key"]), image_mime(data), data, width, height, original, metadata, resized)

    def get(self, key: str) -> tuple[bytes, dict[str, Any]]:
        if not KEY_RE.fullmatch(str(key or "")):
            raise MediaError("a media key must be 32 lowercase hex characters")
        metadata = self.root / f"{key}.json"
        try:
            meta = json.loads(metadata.read_text(encoding="utf-8"))
            name = str(meta.get("file") or "")
            if not name or Path(name).name != name:
                raise ValueError("invalid media filename")
            original = self.root / name
            if original.resolve().parent != self.root.resolve() or not original.is_file():
                raise FileNotFoundError(name)
            return original.read_bytes(), meta
        except (OSError, ValueError) as exc:
            raise MediaError(f"no stored picture with key {key}") from exc

    def prepare_key(self, key: str,
                    shrinker: Optional[Callable[[bytes, int, int], bytes]] = None,
                    resizer: Optional[Callable[[bytes, int, int], bytes]] = None) -> PreparedImage:
        data, meta = self.get(key)
        return self.prepare(data, str(meta.get("name") or ""), shrinker=shrinker, resizer=resizer)


def prepare_image(data: bytes, name: Optional[str] = None, home: Optional[Path] = None,
                  root: Optional[Path] = None,
                  shrinker: Optional[Callable[[bytes, int, int], bytes]] = None,
                  resizer: Optional[Callable[[bytes, int, int], bytes]] = None) -> PreparedImage:
    """Prepare one image in the active home's media store (or an explicit media directory)."""
    store = MediaStore(root) if root is not None else MediaStore(Path(home) / "media" if home is not None else None)
    return store.prepare(data, name=name, shrinker=shrinker, resizer=resizer)


def _sips_format(mime: str) -> str:
    return {"image/jpeg": "jpeg", "image/png": "png", "image/gif": "gif"}.get(mime, "png")


def _run_image_command(command: list[str], output: Path) -> bytes:
    try:
        done = subprocess.run(command, capture_output=True, timeout=45)
    except (OSError, subprocess.SubprocessError) as exc:
        raise MediaError(f"image resizer could not run ({exc})") from None
    if done.returncode != 0 or not output.exists() or not output.stat().st_size:
        detail = (done.stderr or done.stdout).decode("utf-8", "replace").strip()[:300]
        raise MediaError(f"image resizer failed{': ' + detail if detail else ''}")
    return output.read_bytes()


def _sips_resize(data: bytes, mime: str, max_edge: int, max_bytes: int) -> bytes:
    if not shutil.which("sips"):
        raise MediaError("no image resizer is available (sips or ImageMagick); an oversized image was not sent")
    width, height = image_dimensions(data)
    target = min(max(width, height), max_edge) if width and height else max_edge
    with tempfile.TemporaryDirectory(prefix="freehand-media-") as tmp:
        folder = Path(tmp)
        source = folder / f"source.{EXTENSIONS.get(mime, 'img')}"
        source.write_bytes(data)
        fmt = _sips_format(mime)
        suffix = {"jpeg": "jpg", "png": "png", "gif": "gif"}.get(fmt, "png")
        output = folder / f"resized.{suffix}"
        command = ["sips", "-Z", str(target), "-s", "format", fmt]
        if mime == "image/jpeg":
            command += ["-s", "formatOptions", "85"]
        command += [str(source), "--out", str(output)]
        best = _run_image_command(command, output)
        if len(best) <= max_bytes and image_mime(best):
            return best
        # A noisy PNG can remain over the byte cap at the right dimensions. A JPEG is
        # smaller and still meets the upstream contract. Lower quality/size only as
        # far as needed; the first attempt above preserves the original format.
        for edge in (target, 1280, 1024, 768):
            if edge <= 0:
                continue
            for quality in (80, 65, 50, 35):
                output = folder / f"resized-{edge}-{quality}.jpg"
                command = ["sips", "-Z", str(edge), "-s", "format", "jpeg", "-s", "formatOptions", str(quality),
                           str(source), "--out", str(output)]
                best = _run_image_command(command, output)
                if len(best) <= max_bytes and image_mime(best) == "image/jpeg":
                    return best
        raise MediaError(f"image could not be reduced to {max_bytes:,} bytes with sips")


def _magick_resize(data: bytes, mime: str, max_edge: int, max_bytes: int) -> bytes:
    executable = shutil.which("magick") or shutil.which("convert")
    if not executable:
        raise MediaError("no image resizer is available (sips or ImageMagick); an oversized image was not sent")
    width, height = image_dimensions(data)
    target = min(max(width, height), max_edge) if width and height else max_edge
    fmt = {"image/jpeg": "jpeg", "image/png": "png", "image/gif": "gif", "image/webp": "webp"}.get(mime, "png")
    with tempfile.TemporaryDirectory(prefix="freehand-media-") as tmp:
        folder = Path(tmp)
        source = folder / f"source.{EXTENSIONS.get(mime, 'img')}"
        source.write_bytes(data)
        base = [executable, str(source), "-auto-orient", "-resize", f"{target}x{target}>", "-strip"]
        output = folder / f"resized.{EXTENSIONS.get(mime, 'png')}"
        command = [*base, f"{fmt}:{output}"]
        best = _run_image_command(command, output)
        if len(best) <= max_bytes and image_mime(best):
            return best
        for edge in (target, 1280, 1024, 768):
            if edge <= 0:
                continue
            for quality in (80, 65, 50, 35):
                output = folder / f"resized-{edge}-{quality}.jpg"
                command = [executable, str(source), "-auto-orient", "-resize", f"{edge}x{edge}>", "-strip",
                           "-quality", str(quality), f"jpeg:{output}"]
                best = _run_image_command(command, output)
                if len(best) <= max_bytes and image_mime(best) == "image/jpeg":
                    return best
        raise MediaError(f"image could not be reduced to {max_bytes:,} bytes with ImageMagick")


def _pillow_resize(data: bytes, mime: str, max_edge: int, max_bytes: int) -> bytes:
    # Pillow 13 requires Python 3.11; never use an older decoder left in a 3.10 environment (as attachments.py).
    if sys.version_info < (3, 11):
        raise MediaError("no image resizer is available (sips, ImageMagick or Pillow); an oversized image was not sent")
    try:
        from PIL import Image, ImageOps
    except ImportError:
        raise MediaError("no image resizer is available (sips, ImageMagick or Pillow); "
                         "an oversized image was not sent") from None
    try:
        with Image.open(BytesIO(data), formats=("PNG", "JPEG", "GIF", "WEBP")) as source:
            if source.width * source.height > 40_000_000:
                raise MediaError("image has too many pixels to resize (limit 40 MP)")
            source.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
            image = ImageOps.exif_transpose(source)
            jpeg = mime == "image/jpeg"
            image = image.convert("RGB" if jpeg else "RGBA")
            out = BytesIO()
            if jpeg:
                image.save(out, "JPEG", quality=85)
            else:
                image.save(out, "PNG", optimize=True)
            if out.tell() <= max_bytes:
                return out.getvalue()
            # As with sips: a noisy PNG can stay over the byte cap at the right size; a JPEG is smaller.
            flat = image.convert("RGB")
            for edge in (max(flat.size), 1280, 1024, 768):
                copy = flat.copy()
                copy.thumbnail((edge, edge), Image.Resampling.LANCZOS)
                for quality in (80, 65, 50, 35):
                    out = BytesIO()
                    copy.save(out, "JPEG", quality=quality)
                    if out.tell() <= max_bytes:
                        return out.getvalue()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        if isinstance(exc, MediaError):
            raise
        raise MediaError(f"image could not be resized with Pillow ({exc.__class__.__name__})") from None
    raise MediaError(f"image could not be reduced to {max_bytes:,} bytes with Pillow")


def shrink_image(data: bytes, max_edge: int, max_bytes: int) -> bytes:
    """Shrink with an available local tool. Never send an oversized fallback."""
    mime = image_mime(data)
    if not mime:
        raise MediaError("not a supported image")
    first: MediaError | None = None
    tools = [(shutil.which("sips"), _sips_resize),
             (shutil.which("magick") or shutil.which("convert"), _magick_resize)]
    for found, resize in tools:
        if found:
            try:
                return resize(data, mime, max_edge, max_bytes)
            except MediaError as exc:
                first = first or exc
    try:
        return _pillow_resize(data, mime, max_edge, max_bytes)
    except MediaError:
        if first is not None:  # Pillow is missing or failed too: the local tool's reason is the more useful one.
            raise first from None
        raise


# ---- pic-summary parsing and one-time image folding ------------------------------------------------------------- #

OPEN = "<pic-summary"
CLOSE = "</pic-summary>"
PIC_SUMMARY = re.compile(r"<pic-summary\b[^>]*>[\s\S]*?</pic-summary>")
UNCLOSED_PIC_SUMMARY = re.compile(r"<pic-summary\b[\s\S]*$")
WELL_FORMED = re.compile(r'<pic-summary n="(\d{1,2})">([\s\S]*?)</pic-summary>')


def _tidy(text: str) -> str:
    text = re.sub(r"[^\S\n]+$", "", text, flags=re.M)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _opening_tail(text: str) -> int:
    for length in range(min(len(OPEN), len(text)), 0, -1):
        if OPEN.startswith(text[-length:]):
            return length
    return 0


def without_pic_summaries(text: str, live: bool = False) -> str:
    """Reply text without complete or unclosed pic-summary blocks."""
    if "<" not in text:
        return text
    words = text
    if OPEN in words:
        words = UNCLOSED_PIC_SUMMARY.sub("", PIC_SUMMARY.sub("", words))
    if live:
        hold = _opening_tail(words)
        words = words[:-hold] if hold else words
    return words if words == text else _tidy(words)


def pic_summaries(text: str) -> dict[int, str]:
    """Well-formed, non-empty summary blocks by picture number; the first wins."""
    found: dict[int, str] = {}
    if OPEN not in text:
        return found
    for match in WELL_FORMED.finditer(text):
        number = int(match.group(1))
        summary = match.group(2).strip()
        if number > 0 and summary and number not in found:
            found[number] = summary
    return found


class PicSummaryFilter:
    """Streaming filter: never emit a complete or partial pic-summary tag."""

    def __init__(self) -> None:
        self.pending = ""

    def push(self, delta: str) -> str:
        self.pending += delta
        out: list[str] = []
        while True:
            at = self.pending.find(OPEN)
            if at < 0:
                hold = _opening_tail(self.pending)
                out.append(self.pending[:-hold] if hold else self.pending)
                self.pending = self.pending[-hold:] if hold else ""
                return "".join(out)
            out.append(self.pending[:at])
            self.pending = self.pending[at:]
            end = self.pending.find(CLOSE)
            if end < 0:
                return "".join(out)
            self.pending = self.pending[end + len(CLOSE):]

    def end(self) -> str:
        rest = self.pending
        self.pending = ""
        if not rest or OPEN.startswith(rest) or rest.startswith(OPEN):
            return ""
        return rest


def picture_placeholder(key: str, number: int) -> str:
    return (f"[attached picture key={key}]\n"
            f"Picture {number}: what was worth keeping from it is in the "
            f"<pic-summary n=\"{number}\"> block of your reply to this message. "
            "read_image opens the original again.")


def picture_fallback(key: str, number: int) -> str:
    return (f"[attached picture key={key}]\n"
            f"Picture {number}: no usable <pic-summary n=\"{number}\"> block was emitted. "
            "Use read_image with this key if the picture is needed again.")


def _decode_data_url(value: Any) -> Optional[bytes]:
    if not isinstance(value, str):
        return None
    match = DATA_URL.match(value)
    if not match:
        return None
    try:
        return base64.b64decode(match.group(2), validate=False)
    except (binascii.Error, ValueError):
        return None


def part_bytes(part: Any) -> Optional[bytes]:
    """The inline bytes of a Responses, Anthropic, or Chat image part, if any."""
    if not isinstance(part, dict):
        return None
    kind = part.get("type")
    if kind == "input_image":
        return _decode_data_url(part.get("image_url"))
    if kind == "image_url":
        raw = part.get("image_url")
        return _decode_data_url(raw.get("url") if isinstance(raw, dict) else raw)
    if kind == "image":
        source = part.get("source") or {}
        if source.get("type") == "base64":
            try:
                return base64.b64decode(str(source.get("data") or ""), validate=False)
            except (binascii.Error, ValueError):
                return None
    return None


def part_digest(part: Any) -> Optional[str]:
    data = part_bytes(part)
    return hashlib.sha256(data).hexdigest() if data is not None else None


def image_digest_counts(value: Any) -> dict[str, int]:
    """Count inline image parts by prepared-bytes digest, using fold_image_parts' traversal shape."""
    counts: dict[str, int] = {}

    def add(child: Any) -> None:
        for digest, count in image_digest_counts(child).items():
            counts[digest] = counts.get(digest, 0) + count

    if isinstance(value, list):
        for part in value:
            if isinstance(part, dict) and part.get("type") in ("input_image", "image", "image_url"):
                digest = part_digest(part)
                if digest:
                    counts[digest] = counts.get(digest, 0) + 1
            elif isinstance(part, dict):
                add(part)
            elif isinstance(part, list):
                add(part)
    elif isinstance(value, dict):
        for key in ("content", "output"):
            child = value.get(key)
            if isinstance(child, (dict, list)):
                add(child)
    return counts


def folded_part(part: dict[str, Any], text: str) -> dict[str, Any]:
    """The same provider-neutral text block shape the image occupied."""
    kind = part.get("type")
    if kind == "image":
        return {"type": "text", "text": text}
    if kind == "image_url":
        return {"type": "text", "text": text}
    return {"type": "input_text", "text": text}


def fold_image_parts(value: Any, replacement_for: Callable[[str], Optional[str]]) -> int:
    """Replace matching images anywhere in provider-shaped content, including tool_result.content.

    *replacement_for* gets the prepared bytes' sha256 and returns the fixed
    placeholder text, or None for an image not introduced by this turn. The
    caller's records ensure each occurrence is consumed once.
    """
    changed = 0
    if isinstance(value, list):
        for i, part in enumerate(value):
            if isinstance(part, dict) and part.get("type") in ("input_image", "image", "image_url"):
                digest = part_digest(part)
                replacement = replacement_for(digest) if digest else None
                if replacement is not None:
                    value[i] = folded_part(part, replacement)
                    changed += 1
            elif isinstance(part, dict):
                changed += fold_image_parts(part, replacement_for)
            elif isinstance(part, list):
                changed += fold_image_parts(part, replacement_for)
    elif isinstance(value, dict):
        for key in ("content", "output"):
            child = value.get(key)
            if isinstance(child, (dict, list)):
                changed += fold_image_parts(child, replacement_for)
    return changed