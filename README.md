# 磁链云播（magnet-web）— 全功能版

FastAPI + libtorrent + ffmpeg 的磁力链接解析、边下边播、HLS 转码与下载 Web 应用。
本仓库用于一键部署到 Render（Docker），也可本地运行：

```bash
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python scripts\serve.py
```

## Render 部署

1. 在 Render 控制台 New → Blueprint，选择本仓库，Apply。
2. 按提示填写环境变量 `ACCESS_PASSWORD`（访问口令，至少 8 位）。
3. 部署完成后打开分配的 `https://<service>.onrender.com`，输入口令即可使用。

## 环境变量

| 名称 | 说明 |
| --- | --- |
| `ACCESS_PASSWORD` | 访问口令（必填） |
| `PORT` | 监听端口（Render 会自动注入） |
| `HOST` | 默认 `0.0.0.0` |
| `BT_PORT` | BT 端口，默认 `6881` |
| `MAGNET_DATA_DIR` | 数据目录，默认 `/data`（Render 免费实例为临时磁盘） |
| `DHT_ENABLED` | 是否启用 DHT，默认 `true` |

## 免费实例注意

- Render 免费实例：0.1 vCPU / 512 MB RAM，15 分钟无访问会休眠，下次打开冷启动约 1 分钟。
- 临时文件系统：重启/重新部署后下载与转码缓存会清空。
- 大文件转码（AVI/RMVB/WMV 等）会较慢；MP4(H.264/AAC)/WebM 可直接边下边播。
