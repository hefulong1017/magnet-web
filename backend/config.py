"""应用配置：默认值 <- .env <- data/config.json <- 环境变量。

安全约束：
- 默认仅监听 127.0.0.1；
- 监听非回环地址时，必须设置不少于 8 位的访问口令，否则拒绝启动。
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import Any

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class ConfigError(ValueError):
    """配置非法。"""


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"无法把 {value!r} 解析为布尔值")


def _parse_env_file(path: Path) -> dict[str, str]:
    """读取简单的 KEY=VALUE .env 文件，不依赖额外库。"""
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        result[key] = value
    return result


@dataclass
class Settings:
    # 服务
    host: str = "127.0.0.1"
    port: int = 8000
    access_password: str = ""
    # 目录（__post_init__ 中解析为绝对路径）
    base_dir: Path = Path(".")
    data_dir: Path = Path("data")
    download_dir: Path = Path("data/downloads")
    transcode_cache_dir: Path = Path("data/transcode_cache")
    session_dir: Path = Path("data/session")
    log_dir: Path = Path("logs")
    # BT 引擎
    bt_port: int = 6881
    dht_enabled: bool = True
    encryption_mode: str = "enabled"  # disabled | enabled | forced
    max_concurrent_tasks: int = 3
    max_parse_concurrent_per_ip: int = 3
    download_limit_kb: int = 0  # 0 表示不限速
    upload_limit_kb: int = 0
    metadata_timeout_sec: int = 90
    # 转码 / 播放
    ffmpeg_path: str = "ffmpeg"
    ffprobe_path: str = "ffprobe"
    transcode_enabled: bool = True
    segment_seconds: int = 6
    transcode_cache_max_gb: float = 10.0
    transcode_cache_max_hours: float = 24.0
    probe_timeout_sec: int = 20
    stream_wait_sec: int = 45
    # 安全 / 限制
    disk_reserve_mb: int = 256
    max_upload_mb: int = 20
    max_input_chars: int = 8192

    def __post_init__(self) -> None:
        base = Path(self.base_dir).expanduser().resolve()
        self.base_dir = base
        for name in ("data_dir", "download_dir", "transcode_cache_dir", "session_dir", "log_dir"):
            value = Path(getattr(self, name)).expanduser()
            if not value.is_absolute():
                value = base / value
            setattr(self, name, value.resolve())

    @property
    def tasks_file(self) -> Path:
        return self.data_dir / "tasks.json"

    @property
    def settings_file(self) -> Path:
        return self.data_dir / "config.json"

    @property
    def is_public_bind(self) -> bool:
        return self.host not in LOOPBACK_HOSTS

    def ensure_dirs(self) -> None:
        for directory in (
            self.data_dir,
            self.download_dir,
            self.transcode_cache_dir,
            self.session_dir,
            self.log_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def validate(self) -> None:
        if not (1 <= self.port <= 65535):
            raise ConfigError("port 必须在 1~65535 之间")
        if not (0 <= self.bt_port <= 65535):
            raise ConfigError("bt_port 必须在 0~65535 之间（0 表示随机端口）")
        if self.encryption_mode not in {"disabled", "enabled", "forced"}:
            raise ConfigError("encryption_mode 只能是 disabled / enabled / forced")
        if not (1 <= self.max_concurrent_tasks <= 50):
            raise ConfigError("max_concurrent_tasks 必须在 1~50 之间")
        if not (1 <= self.max_parse_concurrent_per_ip <= 50):
            raise ConfigError("max_parse_concurrent_per_ip 必须在 1~50 之间")
        if self.download_limit_kb < 0 or self.upload_limit_kb < 0:
            raise ConfigError("限速值不能为负数（0 表示不限速）")
        if not (10 <= self.metadata_timeout_sec <= 600):
            raise ConfigError("metadata_timeout_sec 必须在 10~600 秒之间")
        if not (1 <= self.segment_seconds <= 15):
            raise ConfigError("segment_seconds 必须在 1~15 秒之间")
        if self.transcode_cache_max_gb <= 0 or self.transcode_cache_max_hours <= 0:
            raise ConfigError("转码缓存上限必须大于 0")
        if not (5 <= self.probe_timeout_sec <= 120):
            raise ConfigError("probe_timeout_sec 必须在 5~120 秒之间")
        if not (5 <= self.stream_wait_sec <= 300):
            raise ConfigError("stream_wait_sec 必须在 5~300 秒之间")
        if not (32 <= self.disk_reserve_mb <= 100000):
            raise ConfigError("disk_reserve_mb 必须在 32~100000 之间")
        if not (1 <= self.max_upload_mb <= 20):
            raise ConfigError("max_upload_mb 必须在 1~20 之间（.torrent 上限 20MB）")
        if not (256 <= self.max_input_chars <= 65536):
            raise ConfigError("max_input_chars 必须在 256~65536 之间")
        if self.is_public_bind and len(self.access_password) < 8:
            raise ConfigError(
                "监听非 127.0.0.1 地址时，必须设置至少 8 位的 access_password（访问口令）"
            )
        if str(self.download_dir) == "/" or str(self.transcode_cache_dir) == "/":
            raise ConfigError("下载目录和转码缓存目录不能设置为根目录")
        if self.download_dir == self.transcode_cache_dir:
            raise ConfigError("下载目录和转码缓存目录不能是同一个目录")
        try:
            self.download_dir.relative_to(self.transcode_cache_dir)
            raise ConfigError("下载目录不能位于转码缓存目录内")
        except ValueError:
            pass
        try:
            self.transcode_cache_dir.relative_to(self.download_dir)
            raise ConfigError("转码缓存目录不能位于下载目录内")
        except ValueError:
            pass

    def public_dict(self) -> dict[str, Any]:
        """返回给前端的安全配置视图：不泄露口令，只暴露是否已设置。"""
        data = asdict(self)
        data.pop("base_dir", None)
        data.pop("data_dir", None)
        data.pop("download_dir", None)
        data.pop("transcode_cache_dir", None)
        data.pop("session_dir", None)
        data.pop("log_dir", None)
        data.pop("access_password", None)
        data["access_password_set"] = bool(self.access_password)
        data["is_public_bind"] = self.is_public_bind
        return data


PERSISTED_KEYS = [
    "host",
    "port",
    "access_password",
    "download_dir",
    "transcode_cache_dir",
    "bt_port",
    "dht_enabled",
    "encryption_mode",
    "max_concurrent_tasks",
    "max_parse_concurrent_per_ip",
    "download_limit_kb",
    "upload_limit_kb",
    "metadata_timeout_sec",
    "ffmpeg_path",
    "ffprobe_path",
    "transcode_enabled",
    "segment_seconds",
    "transcode_cache_max_gb",
    "transcode_cache_max_hours",
    "probe_timeout_sec",
    "stream_wait_sec",
    "disk_reserve_mb",
    "max_upload_mb",
    "max_input_chars",
]

ENV_KEYS = {
    "HOST": "host",
    "PORT": "port",
    "ACCESS_PASSWORD": "access_password",
    "DOWNLOAD_DIR": "download_dir",
    "TRANSCODE_CACHE_DIR": "transcode_cache_dir",
    "BT_PORT": "bt_port",
    "DHT_ENABLED": "dht_enabled",
    "ENCRYPTION_MODE": "encryption_mode",
    "MAX_CONCURRENT_TASKS": "max_concurrent_tasks",
    "MAX_PARSE_CONCURRENT_PER_IP": "max_parse_concurrent_per_ip",
    "DOWNLOAD_LIMIT_KB": "download_limit_kb",
    "UPLOAD_LIMIT_KB": "upload_limit_kb",
    "METADATA_TIMEOUT_SEC": "metadata_timeout_sec",
    "FFMPEG_PATH": "ffmpeg_path",
    "FFPROBE_PATH": "ffprobe_path",
    "TRANSCODE_ENABLED": "transcode_enabled",
    "TRANSCODE_CACHE_MAX_GB": "transcode_cache_max_gb",
    "TRANSCODE_CACHE_MAX_HOURS": "transcode_cache_max_hours",
    "STREAM_WAIT_SEC": "stream_wait_sec",
    "DISK_RESERVE_MB": "disk_reserve_mb",
    "MAX_UPLOAD_MB": "max_upload_mb",
    "MAX_INPUT_CHARS": "max_input_chars",
}

INT_FIELDS = {
    "port", "bt_port", "max_concurrent_tasks", "max_parse_concurrent_per_ip",
    "download_limit_kb", "upload_limit_kb", "metadata_timeout_sec",
    "segment_seconds", "probe_timeout_sec", "stream_wait_sec",
    "disk_reserve_mb", "max_upload_mb", "max_input_chars",
}
FLOAT_FIELDS = {"transcode_cache_max_gb", "transcode_cache_max_hours"}
BOOL_FIELDS = {"dht_enabled", "transcode_enabled"}


def coerce_setting(key: str, value: Any) -> Any:
    """把来自 JSON / 表单 / 环境变量的值转换为字段类型。"""
    if key in BOOL_FIELDS:
        return _parse_bool(value)
    if key in INT_FIELDS:
        if isinstance(value, bool):
            raise ConfigError(f"{key} 必须是整数")
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"{key} 必须是整数") from exc
    if key in FLOAT_FIELDS:
        if isinstance(value, bool):
            raise ConfigError(f"{key} 必须是数字")
        try:
            return float(value)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"{key} 必须是数字") from exc
    if key in {"access_password", "host", "ffmpeg_path", "ffprobe_path", "encryption_mode"}:
        return "" if value is None else str(value)
    if key in {"download_dir", "transcode_cache_dir"}:
        return Path(str(value))
    return value


def load_settings(base_dir: str | Path | None = None) -> Settings:
    """按优先级加载配置。"""
    base = Path(base_dir or os.environ.get("MAGNET_BASE_DIR") or Path(__file__).resolve().parent.parent)
    base = base.expanduser().resolve()

    # 默认目录以 base 为根；先构造，保证 __post_init__ 解析相对路径。
    raw: dict[str, Any] = {}
    env_file = _parse_env_file(base / ".env")
    data_dir = Path(os.environ.get("MAGNET_DATA_DIR") or env_file.get("MAGNET_DATA_DIR") or "data")
    if not data_dir.is_absolute():
        data_dir = base / data_dir
    raw["data_dir"] = data_dir.resolve()
    raw["download_dir"] = raw["data_dir"] / "downloads"
    raw["transcode_cache_dir"] = raw["data_dir"] / "transcode_cache"
    raw["session_dir"] = raw["data_dir"] / "session"
    raw["log_dir"] = base / "logs"
    raw["base_dir"] = base

    # 1) 配置文件
    config_file = raw["data_dir"] / "config.json"
    if config_file.is_file():
        try:
            loaded = json.loads(config_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"配置文件 {config_file} 不是合法 JSON：{exc}") from exc
        if not isinstance(loaded, dict):
            raise ConfigError("配置文件顶层必须是 JSON 对象")
        for key in PERSISTED_KEYS:
            if key in loaded and loaded[key] is not None:
                raw[key] = coerce_setting(key, loaded[key])

    # 2) .env（仅对显式出现的键覆盖）
    env_names = {f.name for f in fields(Settings)}
    for key, env_key in ENV_KEYS.items():
        if key in env_file:
            raw[key] = coerce_setting(key, env_file[env_key])
    for key in ("download_dir", "transcode_cache_dir"):
        if key.upper() in env_file:
            raw[key] = coerce_setting(key, env_file[key.upper()])

    # 3) 进程环境变量（最高优先级）
    for env_key, key in ENV_KEYS.items():
        if env_key in os.environ:
            raw[key] = coerce_setting(key, os.environ[env_key])
    for key in ("download_dir", "transcode_cache_dir"):
        if key.upper() in os.environ:
            raw[key] = coerce_setting(key, os.environ[key.upper()])

    settings = Settings(**{k: v for k, v in raw.items() if k in env_names})
    settings.validate()
    settings.ensure_dirs()
    return settings


def build_updated_settings(current: Settings, patch: dict[str, Any]) -> tuple[Settings, list[str]]:
    """校验 PUT /api/settings 的补丁并返回新配置与需重启项。"""
    if not isinstance(patch, dict):
        raise ConfigError("请求体必须是 JSON 对象")
    allowed = set(PERSISTED_KEYS)
    unknown = sorted(set(patch) - allowed - {"access_password_set", "is_public_bind"})
    if unknown:
        raise ConfigError(f"未知配置项：{', '.join(unknown)}")

    values = asdict(current)
    # asdict 会保留 Path，Settings.__post_init__ 会重新解析相对路径。
    changes: dict[str, Any] = {}
    for key, value in patch.items():
        if key not in allowed:
            continue
        # 前端不会拿到明文口令；空字符串只有在显式提供时才表示清除。
        if key == "access_password" and value is None:
            continue
        changes[key] = coerce_setting(key, value)

    new_settings = replace(current, **changes)
    new_settings.__post_init__()
    new_settings.validate()
    new_settings.ensure_dirs()

    restart_fields = (
        "host", "port", "download_dir", "transcode_cache_dir", "bt_port",
        "dht_enabled", "encryption_mode",
    )
    restart_required = [k for k in restart_fields if getattr(current, k) != getattr(new_settings, k)]
    return new_settings, restart_required


def save_settings(settings: Settings) -> None:
    """原子写入 data/config.json，权限收紧为 600。"""
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {}
    for key in PERSISTED_KEYS:
        value = getattr(settings, key)
        if isinstance(value, Path):
            value = str(value)
        data[key] = value
    tmp = settings.settings_file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, settings.settings_file)