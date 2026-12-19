#!/usr/bin/env python3
"""跨平台启动入口：读取配置中的 host / port 后启动 uvicorn。

start.sh / start.bat 都会调用本脚本，保证在设置页修改 host/port 后重启即可生效。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> int:
    try:
        import uvicorn
    except ImportError:
        print("缺少依赖 uvicorn，请先运行：python -m pip install -r requirements.txt")
        return 1
    try:
        from backend.config import ConfigError, load_settings
        settings = load_settings(ROOT)
    except ConfigError as exc:
        print(f"配置错误：{exc}")
        return 2
    except Exception as exc:  # 例如 libtorrent 未安装时的其他导入错误
        print(f"启动前检查配置失败：{exc}")
        return 2

    if settings.is_public_bind and not settings.access_password:
        print("拒绝启动：监听非 127.0.0.1 地址时必须设置访问口令。")
        return 2
    print(f"磁力云播启动：http://{settings.host}:{settings.port}  （Ctrl+C 停止）")
    uvicorn.run("backend.app:app", host=settings.host, port=settings.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
