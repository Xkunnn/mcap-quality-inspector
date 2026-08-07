# MCAP Quality Inspector

MCAP 文件质检工作台，组合了可部署的 Web 界面和仅在用户电脑运行的本地 Agent。MCAP 原文件、视频、分析报告和 LeRobot 数据集不会上传到前端托管平台。

## 功能

- MCAP 格式、完整性、大小、路径和 SHA-256 安全预检；
- RGB、Depth、IMU 采集质量与时间同步分析；
- 视频导出、批量任务和 LeRobot V3.0 数据集转换；
- 本地设备录制、远程 MCAP 复制与质量报告；
- 自动执行测试、构建、依赖漏洞、静态代码和敏感信息扫描。

安全预检与数据质量是两个独立结论：安全检查决定文件能否进入处理链，质量检查判断有效传感器数据是否达到目标。安全检查失败的文件不能运行分析、重试或 LeRobot 转换。

## 实际界面

### 上传与任务工作台

![MCAP Quality Inspector 上传与任务工作台](docs/images/web-workspace.png)

### 文件安全与质量结果

![MCAP 文件安全与质量检测结果](docs/images/security-result.png)

第二张截图使用最小合法 MCAP 实测：文件结构安全检查为 `PASS`，但由于不包含传感器 Topic，数据质量结论为 `FAIL`。这展示了安全预检与内容质量检测相互独立。

## 目录

- `web/`：React/Next.js 前端，连接 `http://127.0.0.1:8765`。
- `agent/`：FastAPI 本地服务、MCAP 分析器和安装脚本。
- `docs/`：实际使用截图、设计与实施记录。

## 本地运行

环境要求：Node.js 22.13+、pnpm 10、Python 3.10–3.13，以及 PATH 中的 `ffmpeg`、`ffprobe`。

```bash
cd agent
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
./start_agent.sh
```

另开终端：

```bash
cd web
pnpm install --frozen-lockfile
pnpm dev
```

Agent 仅监听 `127.0.0.1:8765`。单文件默认上限为 20 GiB，可通过 `MCAP_MAX_UPLOAD_BYTES` 调整。

## 验证

```bash
cd agent && .venv/bin/python -m unittest discover -p 'test_*.py' -v
cd web && pnpm lint && pnpm test
```

安全问题请按 [SECURITY.md](SECURITY.md) 私下报告。项目使用 [MIT License](LICENSE)。
