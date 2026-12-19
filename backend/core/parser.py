"""磁力链接与 .torrent 文件解析（不依赖 libtorrent，方便离线校验与兼容老种子）。

支持范围：
- magnet: xt=urn:btih（40 位 hex / 32 位 base32）、xt=urn:btmh（BEP-52 v2）、
  多个 xt / 多个 tr / ws / dn / xl / so；文本中夹带的磁力链接自动提取；
- 单独粘贴 40 位 info-hash；
- BEP-3 单文件、多文件、嵌套目录；BEP-52 v2 与 hybrid；
- 非 UTF-8 文件名（GBK/GB18030、Big5、Shift_JIS、CP1252 等）自动检测；
- announce 与 announce-list。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import html
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from .errors import AppError

# 可选依赖：装了 charset-normalizer 时优先用统计检测；没装则仍可回退到 gb18030。
try:  # pragma: no cover - 取决于运行环境
    from charset_normalizer import from_bytes as _charset_from_bytes
except Exception:  # pragma: no cover
    _charset_from_bytes = None

HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
BASE32_32_RE = re.compile(r"^[A-Z2-7]{32}$", re.IGNORECASE)
MAGNET_RE = re.compile(
    r"magnet:\?[^\s\"'<>“”‘’《》「」『』【】\[\]()（）{}，。；、：！？]+",
    re.IGNORECASE,
)
TRAILING_PUNCT = ".,;:!?，。；：！？、）"

VIDEO_EXTS = {
    "mp4", "m4v", "mov", "mkv", "webm", "avi", "wmv", "flv", "f4v", "mpg", "mpeg",
    "mpe", "ts", "m2ts", "mts", "vob", "ogv", "ogm", "rm", "rmvb", "3gp", "3g2",
    "asf", "divx", "m2v", "dat", "tp", "trp", "xvid", "drc", "wtv",
}
AUDIO_EXTS = {
    "mp3", "flac", "aac", "m4a", "m4b", "ogg", "oga", "opus", "wav", "wma", "ape",
    "alac", "dts", "ac3", "eac3", "mka", "amr", "aiff", "aif", "mid", "midi", "weba",
    "tak", "tta", "wv", "mpc", "ra", "rm", "caf",
}
IMAGE_EXTS = {
    "jpg", "jpeg", "png", "gif", "webp", "bmp", "tif", "tiff", "svg", "avif", "heic",
    "heif", "ico", "psd",
}
SUBTITLE_EXTS = {"srt", "ass", "ssa", "vtt", "sub", "lrc", "smi", "sbv"}
ARCHIVE_EXTS = {
    "zip", "rar", "7z", "tar", "gz", "bz2", "xz", "zst", "lz", "iso", "img", "cab",
    "arj", "lzh", "tgz", "tbz2", "txz", "jar", "apk", "dmg", "vhd", "vmdk",
}

# 字符打分使用的权重：常见文本字符加分，控制字符/替换符重罚。
_FALLBACK_ENCODINGS = ("gb18030", "big5", "shift_jis", "cp1252")
_ENCODING_ALIASES = {
    "gb2312": "gb18030",
    "gbk": "gb18030",
    "cp936": "gb18030",
    "gb18030": "gb18030",
    "big5": "big5",
    "big5hkscs": "big5",
    "cp950": "big5",
    "shift_jis": "shift_jis",
    "shift-jis": "shift_jis",
    "sjis": "shift_jis",
    "cp932": "shift_jis",
    "windows-1252": "cp1252",
    "cp1252": "cp1252",
    "latin-1": "cp1252",
    "iso-8859-1": "cp1252",
}


class TorrentParseError(ValueError):
    """Bencode 或种子结构错误。"""


# ---------------------------------------------------------------------------
# Bencode
# ---------------------------------------------------------------------------

class _BencodeDecoder:
    def __init__(self, data: bytes, max_depth: int = 100, max_items: int = 3_000_000) -> None:
        self.data = data
        self.pos = 0
        self.max_depth = max_depth
        self.max_items = max_items
        self.items = 0

    def _need(self, count: int) -> None:
        if count < 0 or self.pos + count > len(self.data):
            raise TorrentParseError("种子文件不完整或已损坏（长度越界）")

    def _parse(self, depth: int, record_spans: bool = False):
        if depth > self.max_depth:
            raise TorrentParseError("种子结构嵌套过深")
        self.items += 1
        if self.items > self.max_items:
            raise TorrentParseError("种子条目数量过多")
        if self.pos >= len(self.data):
            raise TorrentParseError("种子文件意外结束")
        char = self.data[self.pos]
        if char == 0x69:  # 'i' 整数
            end = self.data.find(b"e", self.pos + 1)
            if end < 0:
                raise TorrentParseError("整数缺少结束符")
            raw = self.data[self.pos + 1:end]
            if not re.fullmatch(rb"-?(0|[1-9][0-9]*)", raw) or raw == b"-0":
                raise TorrentParseError("整数编码非法")
            self.pos = end + 1
            return int(raw)
        if char == 0x6C:  # 'l' 列表
            self.pos += 1
            result = []
            while True:
                self._need(1)
                if self.data[self.pos] == 0x65:
                    self.pos += 1
                    return result
                result.append(self._parse(depth + 1))
        if char == 0x64:  # 'd' 字典
            self.pos += 1
            result: dict[bytes, Any] = {}
            spans: dict[bytes, tuple[int, int]] = {}
            while True:
                self._need(1)
                if self.data[self.pos] == 0x65:
                    self.pos += 1
                    return (result, spans) if record_spans else result
                key = self._parse(depth + 1)
                if not isinstance(key, bytes):
                    raise TorrentParseError("字典键必须是字节串")
                start = self.pos
                value = self._parse(depth + 1)
                end = self.pos
                result[key] = value
                if record_spans:
                    spans[key] = (start, end)
            return (result, spans) if record_spans else result
        if 0x30 <= char <= 0x39:  # 字节串
            colon = self.data.find(b":", self.pos)
            if colon < 0 or colon - self.pos > 12:
                raise TorrentParseError("字节串长度非法")
            length_raw = self.data[self.pos:colon]
            if not re.fullmatch(rb"0|[1-9][0-9]*", length_raw):
                raise TorrentParseError("字节串长度非法")
            length = int(length_raw)
            start = colon + 1
            end = start + length
            if end > len(self.data):
                raise TorrentParseError("字节串越界")
            self.pos = end
            return self.data[start:end]
        raise TorrentParseError(f"未知的 bencode 标记：0x{char:02x}")


def bdecode_with_info_span(data: bytes) -> tuple[Any, bytes]:
    """解析 bencode，并返回顶层 info 字典在原始字节中的精确切片。"""
    if not isinstance(data, (bytes, bytearray)):
        raise TorrentParseError("种子数据必须是字节串")
    if not data:
        raise TorrentParseError("种子文件为空")
    decoder = _BencodeDecoder(bytes(data))
    value, spans = decoder._parse(0, record_spans=True)  # type: ignore[misc]
    if decoder.pos != len(data):
        # 有些老种子末尾带换行或补齐字节，容忍纯空白；其他垃圾字节视为损坏。
        tail = data[decoder.pos:]
        if tail.strip(b"\x00\r\n\t "):
            raise TorrentParseError("种子文件末尾存在多余数据")
    if not isinstance(value, dict):
        raise TorrentParseError("种子文件顶层必须是字典")
    if b"info" not in spans:
        raise TorrentParseError("种子缺少 info 字段")
    start, end = spans[b"info"]
    return value, data[start:end]


# ---------------------------------------------------------------------------
# 文件名编码识别
# ---------------------------------------------------------------------------

def _normalize_encoding_name(name: str) -> str | None:
    key = name.strip().lower().replace("_", "-")
    if key in _ENCODING_ALIASES:
        return _ENCODING_ALIASES[key]
    # 有些检测器返回 "gb18030" / "big5" 之外的长名称
    if "gb" in key or "936" in key:
        return "gb18030"
    if "big5" in key or "950" in key:
        return "big5"
    if "shift" in key or "932" in key or "sjis" in key:
        return "shift_jis"
    if "1252" in key or "8859" in key:
        return "cp1252"
    return None


def _try_decode(raw: bytes, encoding: str) -> str | None:
    try:
        text = raw.decode(encoding, errors="strict")
    except (UnicodeDecodeError, LookupError):
        return None
    if "\ufffd" in text or "\x00" in text:
        return None
    return text


def _text_score(text: str) -> float:
    score = 0.0
    for ch in text:
        code = ord(ch)
        if ch in "\r\n\t":
            score += 0.1
        elif 0x20 <= code <= 0x7E:
            score += 0.2
        elif 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF:
            score += 3.0
        elif 0x3040 <= code <= 0x30FF:  # 假名
            score += 2.5
        elif 0xAC00 <= code <= 0xD7AF:  # 韩文
            score += 2.5
        elif 0x3000 <= code <= 0x303F or 0xFF00 <= code <= 0xFFEF:  # 全角标点
            score += 1.5
        elif code < 0x20 or code == 0x7F or 0xE000 <= code <= 0xF8FF:
            score -= 15.0
        elif 0x80 <= code <= 0x2FFF:
            score += 0.1
        else:
            score -= 0.2
    return score


def _detect_fallback_encoding(samples: list[bytes]) -> str:
    """对无法按 UTF-8 解码的文件名样本选择编码。

    顺序：charset-normalizer 检测 -> 候选编码打分（gb18030 优先）-> gb18030 兜底。
    """
    non_utf8 = []
    for raw in samples:
        if not raw:
            continue
        if _try_decode(raw, "utf-8") is None:
            non_utf8.append(raw)
    if not non_utf8:
        return "utf-8"
    blob = b"\n".join(non_utf8)[:262144]

    if _charset_from_bytes is not None:
        try:
            best_match = _charset_from_bytes(blob).best()
            if best_match is not None and best_match.encoding:
                normalized = _normalize_encoding_name(best_match.encoding)
                if normalized and _try_decode(blob, normalized) is not None:
                    # 只有当样本确实包含非 ASCII 字节时，检测结果才值得信任。
                    if any(byte >= 0x80 for byte in blob):
                        return normalized
        except Exception:
            pass

    best_encoding = "gb18030"
    best_score = float("-inf")
    for encoding in _FALLBACK_ENCODINGS:
        text = _try_decode(blob, encoding)
        if text is None:
            continue
        score = _text_score(text)
        # gb18030 作为中文种子最常见的兜底编码，同分时优先。
        if encoding == "gb18030":
            score += 0.01
        if score > best_score:
            best_score = score
            best_encoding = encoding
    return best_encoding


def _decode_text(raw: Any, fallback: str) -> str:
    if isinstance(raw, str):
        return raw
    if not isinstance(raw, (bytes, bytearray)):
        return ""
    raw = bytes(raw)
    if not raw:
        return ""
    text = _try_decode(raw, "utf-8")
    if text is not None:
        return text
    text = _try_decode(raw, fallback)
    if text is not None:
        return text
    # 最后兜底：先 gb18030，再 latin-1（永不抛异常）
    return raw.decode("gb18030", errors="replace") if fallback != "gb18030" else raw.decode("latin-1", errors="replace")


# ---------------------------------------------------------------------------
# 路径与文件类型
# ---------------------------------------------------------------------------

def sanitize_component(value: str) -> str:
    """清理单个路径片段：去掉控制字符、分隔符与 ../ 穿越片段。"""
    text = str(value).replace("\x00", "")
    text = re.sub(r"[\x00-\x1f\x7f]", "", text)
    text = text.replace("/", "_").replace("\\", "_").strip()
    if text in {"", ".", ".."}:
        return "_"
    # Windows 保留名不影响 Linux，但统一替换可避免跨平台存储异常。
    if len(text) > 240:
        stem, dot, ext = text.rpartition(".")
        if dot and len(ext) <= 16:
            text = stem[: 240 - len(ext) - 1] + "." + ext
        else:
            text = text[:240]
    return text


def sanitize_rel_path(value: str) -> str:
    raw = str(value).replace("\\", "/")
    parts = [sanitize_component(part) for part in raw.split("/") if part not in {"", "."}]
    if not parts:
        return "_"
    # 统一用 "_" 替换 ".."，路径始终相对任务目录。
    return "/".join("_" if part == ".." else part for part in parts)


def classify_extension(path: str) -> str:
    suffix = PurePosixPath(path).suffix.lower().lstrip(".")
    if suffix in VIDEO_EXTS:
        return "video"
    if suffix in AUDIO_EXTS:
        return "audio"
    if suffix in SUBTITLE_EXTS:
        return "subtitle"
    if suffix in IMAGE_EXTS:
        return "image"
    if suffix in ARCHIVE_EXTS:
        return "archive"
    return "other"


def make_file_entry(index: int, path: str, size: int) -> dict[str, Any]:
    clean_path = sanitize_rel_path(path)
    kind = classify_extension(clean_path)
    return {
        "index": index,
        "path": clean_path,
        "size": max(0, int(size)),
        "kind": kind,
        "playable": kind in {"video", "audio"},
        "priority": 0,
        "selected": False,
    }


def default_priorities(files: list[dict[str, Any]], select_only: list[int] | None = None) -> list[int]:
    """计算新任务的默认文件优先级。

    - 磁力带 so 参数：只选指定索引；
    - 文件数 <= 20：全部选择；
    - 大种子：优先选视频+字幕，其次音频，再其次最多 10 个非空文件，避免误下几十 GB。
    """
    count = len(files)
    if not count:
        return []
    if select_only:
        chosen = set(i for i in select_only if 0 <= i < count)
        return [4 if i in chosen else 0 for i in range(count)]
    if count <= 20:
        return [4 if int(f.get("size", 0)) > 0 else 0 for f in files]
    kinds = {f.get("kind") for f in files}
    priorities = [0] * count
    if "video" in kinds:
        for i, f in enumerate(files):
            if f.get("kind") == "video" and f.get("size", 0) > 0:
                priorities[i] = 4
            elif f.get("kind") == "subtitle":
                priorities[i] = 1
        return priorities
    if "audio" in kinds:
        for i, f in enumerate(files):
            if f.get("kind") == "audio" and f.get("size", 0) > 0:
                priorities[i] = 4
        return priorities
    chosen = 0
    for i, f in enumerate(files):
        if f.get("size", 0) > 0:
            priorities[i] = 4
            chosen += 1
            if chosen >= 10:
                break
    return priorities


# ---------------------------------------------------------------------------
# 磁力链接
# ---------------------------------------------------------------------------

@dataclass
class ParsedSource:
    kind: str  # magnet | torrent
    uri: str = ""
    info_hash: str = ""
    v1_hash: str = ""
    v2_hash: str = ""
    name: str = ""
    total_size: int = 0
    num_files: int = 0
    files: list[dict[str, Any]] = field(default_factory=list)
    trackers: list[str] = field(default_factory=list)
    web_seeds: list[str] = field(default_factory=list)
    select_only: list[int] = field(default_factory=list)
    original_filename: str = ""

    @property
    def best_hash(self) -> str:
        return self.v1_hash or self.info_hash

    def to_public_dict(self, include_files: bool = True) -> dict[str, Any]:
        data = {
            "kind": self.kind,
            "info_hash": self.info_hash,
            "v1_hash": self.v1_hash,
            "v2_hash": self.v2_hash,
            "name": self.name,
            "total_size": self.total_size,
            "num_files": self.num_files,
            "trackers": self.trackers,
            "web_seeds": self.web_seeds,
        }
        if include_files:
            data["files"] = self.files
        return data


def _b32_decode(text: str) -> bytes | None:
    cleaned = text.strip().replace("=", "").upper()
    if not cleaned or not re.fullmatch(r"[A-Z2-7]+", cleaned) or len(cleaned) % 8 not in {0, 2, 4, 5, 7}:
        return None
    padding = "=" * ((8 - len(cleaned) % 8) % 8)
    try:
        return base64.b32decode(cleaned + padding, casefold=False)
    except (binascii.Error, ValueError):
        return None


def _parse_btih(value: str) -> str | None:
    if HEX40_RE.fullmatch(value):
        return value.lower()
    if BASE32_32_RE.fullmatch(value):
        raw = _b32_decode(value)
        if raw is not None and len(raw) == 20:
            return raw.hex()
    return None


def _parse_btmh(value: str) -> bytes | None:
    """解析 urn:btmh，返回 32 字节 SHA-256；支持 hex multihash（1220+64hex）与 base32。"""
    if HEX64_RE.fullmatch(value):
        return bytes.fromhex(value)
    if re.fullmatch(r"[0-9a-fA-F]{68}", value) and value[:4].lower() == "1220":
        return bytes.fromhex(value[4:])
    raw = _b32_decode(value)
    if raw is None:
        return None
    if len(raw) == 34 and raw[:2] == b"\x12\x20":  # sha2-256 multihash 前缀
        return raw[2:]
    if len(raw) == 32:
        return raw
    return None


def _magnet_pairs(uri: str) -> list[tuple[str, bytes]]:
    question = uri.find("?")
    if question < 0:
        raise AppError("INVALID_MAGNET", "磁力链接缺少 ? 查询参数")
    query = uri[question + 1:]
    pairs: list[tuple[str, bytes]] = []
    for part in query.split("&"):
        if not part:
            continue
        if "=" in part:
            key, value = part.split("=", 1)
        else:
            key, value = part, ""
        key_text = key.strip().lower()
        try:
            value_bytes = _percent_decode(value)
        except Exception:
            continue
        pairs.append((key_text, value_bytes))
    return pairs


def _percent_decode(value: str) -> bytes:
    # 不用 unquote_to_bytes 的宽松行为处理非法 %；手工解析以便拒绝坏编码。
    result = bytearray()
    i = 0
    raw = value.encode("ascii", errors="strict") if all(ord(c) < 128 for c in value) else None
    if raw is None:
        # 包含非 ASCII 字符时，先按 UTF-8 转字节再处理其中的 %xx
        raw = value.encode("utf-8", errors="strict")
    while i < len(raw):
        byte = raw[i]
        if byte == 0x25:  # '%'
            if i + 2 >= len(raw):
                raise ValueError("percent escape truncated")
            try:
                result.append(int(raw[i + 1:i + 3], 16))
            except ValueError as exc:
                raise ValueError("invalid percent escape") from exc
            i += 3
        else:
            result.append(byte)
            i += 1
    return bytes(result)


def _decode_dn(raw: bytes) -> str:
    for encoding in ("utf-8", "gb18030", "big5", "shift_jis", "cp1252"):
        text = _try_decode(raw, encoding)
        if text is not None:
            return text.strip()[:1000]
    return raw.decode("latin-1", errors="replace")[:1000]


def _parse_select_only(tokens: list[bytes]) -> list[int]:
    selected: set[int] = set()
    for token in tokens:
        text = token.decode("ascii", errors="ignore")
        for chunk in re.split(r"[,;]", text):
            chunk = chunk.strip()
            if not chunk:
                continue
            if "-" in chunk:
                left, _, right = chunk.partition("-")
                if left.isdigit() and right.isdigit():
                    start, end = int(left), int(right)
                    if 0 <= start <= end <= 1_000_000 and end - start <= 50_000:
                        selected.update(range(start, end + 1))
            elif chunk.isdigit():
                value = int(chunk)
                if 0 <= value <= 1_000_000 and len(selected) < 50_000:
                    selected.add(value)
    return sorted(selected)


def _is_valid_tracker(value: str) -> bool:
    if not value or len(value) > 2048 or any(ch.isspace() for ch in value):
        return False
    return bool(re.match(r"^(udp|https?|wss?)://[^\s/]+", value, re.IGNORECASE))


def _dedupe_keep_order(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def parse_magnet(uri: str) -> ParsedSource:
    """解析一条已经清洗过的磁力链接；不合法时抛 AppError(INVALID_MAGNET)。"""
    text = html.unescape(uri).strip()
    if not re.match(r"^magnet:\?", text, re.IGNORECASE):
        raise AppError("INVALID_MAGNET", "不是合法的 magnet 链接（应以 magnet:? 开头）")
    if len(text) > 65536:
        raise AppError("INVALID_MAGNET", "磁力链接过长")

    pairs = _magnet_pairs(text)
    v1_hash = ""
    v2_hash_bytes: bytes | None = None
    name = ""
    xl: int | None = None
    trackers: list[str] = []
    web_seeds: list[str] = []
    so_tokens: list[bytes] = []
    seen_xt: set[str] = set()

    for key, raw in pairs:
        if key == "xt":
            value = raw.decode("utf-8", errors="replace").strip()
            lower = value.lower()
            if lower.startswith("urn:btih:"):
                parsed = _parse_btih(value[9:])
                if parsed is None:
                    raise AppError("INVALID_MAGNET", "xt=urn:btih 后的 info-hash 既不是 40 位十六进制，也不是 32 位 Base32")
                if parsed not in seen_xt:
                    seen_xt.add(parsed)
                    v1_hash = v1_hash or parsed
            elif lower.startswith("urn:btmh:"):
                parsed_v2 = _parse_btmh(value[9:])
                if parsed_v2 is None:
                    raise AppError("INVALID_MAGNET", "xt=urn:btmh 的 v2 哈希格式不合法")
                if v2_hash_bytes is None:
                    v2_hash_bytes = parsed_v2
        elif key == "dn":
            if not name:
                name = _decode_dn(raw)
        elif key == "tr":
            value = raw.decode("utf-8", errors="replace").strip()
            if _is_valid_tracker(value) and len(trackers) < 200:
                trackers.append(value)
        elif key == "ws":
            value = raw.decode("utf-8", errors="replace").strip()
            if re.match(r"^https?://", value, re.IGNORECASE) and len(value) <= 2048 and len(web_seeds) < 100:
                web_seeds.append(value)
        elif key == "xl":
            try:
                xl = max(0, int(raw.decode("ascii", errors="ignore")))
            except ValueError:
                xl = None
        elif key == "so":
            so_tokens.append(raw)

    if not v1_hash and v2_hash_bytes is None:
        raise AppError("INVALID_MAGNET", "磁力链接缺少有效的 xt=urn:btih 或 xt=urn:btmh 参数")

    v2_hash = v2_hash_bytes.hex() if v2_hash_bytes else ""
    info_hash = v1_hash or v2_hash[:40]
    trackers = _dedupe_keep_order(trackers)
    web_seeds = _dedupe_keep_order(web_seeds)
    select_only = _parse_select_only(so_tokens)

    # 统一重建磁力 URI，去掉未知/注入参数，并保留 libtorrent 需要的 xt/tr/ws/so。
    parts: list[str] = []
    if v1_hash:
        parts.append("xt=urn%3Abtih%3A" + v1_hash)
    if v2_hash_bytes:
        # BEP-52 标准写法为 1220 + 64 位小写 hex；libtorrent 2.0 不接受 base32 形式的 btmh
        parts.append("xt=urn%3Abtmh%3A1220" + v2_hash_bytes.hex())
    if name:
        from urllib.parse import quote
        parts.append("dn=" + quote(name, safe=""))
    for tracker in trackers:
        from urllib.parse import quote
        parts.append("tr=" + quote(tracker, safe=""))
    for seed in web_seeds:
        from urllib.parse import quote
        parts.append("ws=" + quote(seed, safe=""))
    if select_only:
        # 保留原始 so 写法，但只接受安全字符的 token
        for token in so_tokens:
            safe = re.sub(r"[^0-9,\-;]", "", token.decode("ascii", errors="ignore"))
            if safe:
                parts.append("so=" + safe)
    normalized_uri = "magnet:?" + "&".join(parts)

    display_name = name or (f"磁力任务 {info_hash[:8]}" if info_hash else "磁力任务")
    return ParsedSource(
        kind="magnet",
        uri=normalized_uri,
        info_hash=info_hash,
        v1_hash=v1_hash,
        v2_hash=v2_hash,
        name=display_name,
        total_size=int(xl or 0),
        num_files=0,
        files=[],
        trackers=trackers,
        web_seeds=web_seeds,
        select_only=select_only,
    )


def extract_magnet(text: str, max_chars: int = 8192) -> str:
    """从用户输入/剪贴板文本中提取并清洗磁力链接。"""
    if not isinstance(text, str):
        raise AppError("INVALID_INPUT", "输入必须是文本")
    if len(text) > max_chars * 4:
        raise AppError("INPUT_TOO_LONG", f"输入内容过长，请控制在 {max_chars} 个字符以内")
    cleaned = (
        text.replace("\ufeff", "")
        .replace("\\u0026", "&")
        .replace("\\/", "/")
        .replace("\u200b", "")
        .replace("\u200c", "")
        .replace("\u200d", "")
        .replace("\u2060", "")
    )
    cleaned = html.unescape(cleaned).strip()
    # 去掉常见的包裹引号与书名号等
    cleaned = cleaned.strip(" \t\r\n\"'“”‘’《》「」『』【】[]()（）{}<>")
    if not cleaned:
        raise AppError("INVALID_MAGNET", "请输入磁力链接或上传 .torrent 文件")

    if HEX40_RE.fullmatch(cleaned):
        magnet = f"magnet:?xt=urn:btih:{cleaned.lower()}"
        parse_magnet(magnet)  # 校验
        return magnet

    matches = [m.group(0).strip(TRAILING_PUNCT) for m in MAGNET_RE.finditer(cleaned)]
    if not matches and cleaned.lower().startswith("magnet:?"):
        matches = [cleaned.strip(TRAILING_PUNCT)]
    if not matches:
        raise AppError("INVALID_MAGNET", "没有在输入中找到合法的磁力链接（需要 magnet:?xt=... 或 40 位 info-hash）")

    last_error: AppError | None = None
    for candidate in matches:
        if len(candidate) > max_chars:
            last_error = AppError("INPUT_TOO_LONG", f"磁力链接过长，请控制在 {max_chars} 个字符以内")
            continue
        try:
            parsed = parse_magnet(candidate)
            return parsed.uri
        except AppError as exc:
            last_error = exc
    raise last_error or AppError("INVALID_MAGNET", "磁力链接不合法")


# ---------------------------------------------------------------------------
# .torrent 解析
# ---------------------------------------------------------------------------

def _iter_raw_name_samples(value: Any, out: list[bytes], limit: int = 200_000, max_samples: int = 800) -> None:
    """迭代收集文件名原始字节样本，用于统一检测回退编码。

    只采样前 ``max_samples`` 个、总字节不超过 ``limit``：大种子（上万文件）下
    避免递归与重复求和的 O(n^2) 开销，同时足够判断整份种子的编码。
    """
    stack: list[Any] = [value]
    total = 0
    while stack and len(out) < max_samples and total < limit:
        node = stack.pop()
        if isinstance(node, (bytes, bytearray)):
            if node and len(node) <= 4096:
                raw = bytes(node)
                out.append(raw)
                total += len(raw)
        elif isinstance(node, dict):
            children = []
            for key, child in node.items():
                if key in {b"name", b"name.utf-8", b"path", b"path.utf-8"}:
                    children.append(child)
                elif key in {b"files", b"file tree"}:
                    children.append(child)
            stack.extend(reversed(children))
        elif isinstance(node, list):
            stack.extend(reversed(node))


def _decode_path_list(raw_list: Any, fallback: str) -> list[str]:
    if not isinstance(raw_list, list):
        return []
    return [_decode_text(part, fallback) for part in raw_list if isinstance(part, (bytes, bytearray))]


def _extract_trackers(meta: dict[bytes, Any]) -> tuple[list[str], list[str]]:
    trackers: list[str] = []
    web_seeds: list[str] = []

    def add_tracker(raw: Any) -> None:
        if isinstance(raw, (bytes, bytearray)):
            text = _decode_text(raw, "utf-8").strip()
            if _is_valid_tracker(text) and len(trackers) < 200:
                trackers.append(text)

    if b"announce" in meta:
        add_tracker(meta[b"announce"])
    announce_list = meta.get(b"announce-list")
    if isinstance(announce_list, list):
        for tier in announce_list:
            if isinstance(tier, list):
                for item in tier:
                    add_tracker(item)
            else:
                add_tracker(tier)

    def add_seed(raw: Any) -> None:
        if isinstance(raw, (bytes, bytearray)):
            text = _decode_text(raw, "utf-8").strip()
            if re.match(r"^https?://", text, re.IGNORECASE) and len(text) <= 2048 and len(web_seeds) < 100:
                web_seeds.append(text)

    if b"url-list" in meta:
        url_list = meta[b"url-list"]
        if isinstance(url_list, list):
            for item in url_list:
                add_seed(item)
        else:
            add_seed(url_list)

    return _dedupe_keep_order(trackers), _dedupe_keep_order(web_seeds)


def _collect_v2_tree(node: Any, prefix: list[str], fallback: str, out: list[tuple[str, int]]) -> None:
    if not isinstance(node, dict):
        return
    # 文件叶子：{"": {"length": N, "pieces root": ...}}
    leaf = node.get(b"")
    if isinstance(leaf, dict) and b"length" in leaf:
        try:
            length = int(leaf[b"length"])
        except (TypeError, ValueError):
            length = 0
        out.append(("/".join(prefix), max(0, length)))
        return
    for key, child in node.items():
        if not isinstance(key, (bytes, bytearray)):
            continue
        component = _decode_text(key, fallback)
        _collect_v2_tree(child, prefix + [component], fallback, out)


def _valid_utf8_bytes(value: Any) -> str | None:
    if not isinstance(value, (bytes, bytearray)):
        return None
    try:
        text = bytes(value).decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None
    return text if "\ufffd" not in text else None


def parse_torrent_bytes(data: bytes, original_filename: str = "") -> ParsedSource:
    """解析 .torrent 字节，返回统一结构。"""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise AppError("INVALID_TORRENT", "种子文件为空")
    if len(data) > 20 * 1024 * 1024:
        raise AppError("TORRENT_TOO_LARGE", "种子文件不能超过 20MB")
    try:
        meta, info_raw = bdecode_with_info_span(bytes(data))
    except TorrentParseError as exc:
        raise AppError("INVALID_TORRENT", f"种子文件不是合法的 bencode：{exc}") from exc

    info = meta.get(b"info")
    if not isinstance(info, dict):
        raise AppError("INVALID_TORRENT", "种子缺少合法的 info 字典")
    if b"pieces" not in info and not (int(info.get(b"meta version", 0) or 0) == 2 and b"file tree" in info):
        raise AppError("INVALID_TORRENT", "种子缺少 pieces 字段，也不是 BEP-52 v2 种子")

    meta_version = int(info.get(b"meta version", 0) or 0)
    is_v2 = meta_version == 2 or b"file tree" in info
    v1_hash = hashlib.sha1(info_raw).hexdigest()
    v2_hash = hashlib.sha256(info_raw).hexdigest() if is_v2 else ""
    info_hash = v1_hash

    # 统一检测回退编码
    samples: list[bytes] = []
    _iter_raw_name_samples(info, samples)
    fallback = _detect_fallback_encoding(samples) if samples else "utf-8"

    # 根名称：优先 name.utf-8
    name = _valid_utf8_bytes(info.get(b"name.utf-8"))
    if not name:
        raw_name = info.get(b"name")
        if isinstance(raw_name, (bytes, bytearray)):
            name = _decode_text(raw_name, fallback)
        elif isinstance(raw_name, str):
            name = raw_name
    name = name or "未命名种子"
    root_clean = sanitize_component(name)

    entries: list[tuple[str, int]] = []
    files_node = info.get(b"files")

    if isinstance(files_node, list) and files_node:
        # v1 / hybrid 的文件列表
        for item in files_node:
            if not isinstance(item, dict):
                continue
            try:
                length = max(0, int(item.get(b"length", 0)))
            except (TypeError, ValueError):
                length = 0
            path_utf8 = item.get(b"path.utf-8")
            parts: list[str] = []
            if isinstance(path_utf8, list):
                decoded = _decode_path_list(path_utf8, "utf-8")
                if decoded and all(_valid_utf8_bytes(p) is not None for p in path_utf8 if isinstance(p, (bytes, bytearray))):
                    parts = decoded
            if not parts:
                parts = _decode_path_list(item.get(b"path"), fallback)
            rel = "/".join(sanitize_component(p) for p in parts if p) or f"file_{len(entries)}"
            entries.append((f"{root_clean}/{rel}", length))
    elif b"length" in info:
        try:
            length = max(0, int(info.get(b"length", 0)))
        except (TypeError, ValueError):
            length = 0
        entries.append((root_clean, length))
    elif is_v2 and isinstance(info.get(b"file tree"), dict):
        # 仅 v2 的文件树
        collected: list[tuple[str, int]] = []
        _collect_v2_tree(info[b"file tree"], [], fallback, collected)
        for rel, length in collected:
            rel_clean = "/".join(sanitize_component(p) for p in rel.replace("\\", "/").split("/") if p)
            entries.append((f"{root_clean}/{rel_clean or 'file'}", length))

    if not entries:
        raise AppError("INVALID_TORRENT", "种子中没有可识别的文件（files / length / file tree 均为空）")

    files = [make_file_entry(i, path, size) for i, (path, size) in enumerate(entries)]
    total_size = sum(f["size"] for f in files)
    trackers, web_seeds = _extract_trackers(meta)

    # 如果 info 自带私有标记，不影响解析，但保留给上层可选使用
    return ParsedSource(
        kind="torrent",
        info_hash=info_hash,
        v1_hash=v1_hash,
        v2_hash=v2_hash,
        name=sanitize_component(name),
        total_size=total_size,
        num_files=len(files),
        files=files,
        trackers=trackers,
        web_seeds=web_seeds,
        original_filename=original_filename,
    )


def parse_source_text(text: str, max_chars: int = 8192) -> ParsedSource:
    """解析用户粘贴的磁力文本，返回统一 ParsedSource。"""
    uri = extract_magnet(text, max_chars=max_chars)
    parsed = parse_magnet(uri)
    return parsed