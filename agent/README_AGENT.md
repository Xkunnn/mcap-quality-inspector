# MCAP Agent

MCAP Agent 是只运行在用户电脑上的本地分析服务，提供 RGB、Depth、IMU
采集分析、视频导出、质量报告、LeRobot V3.0 转换和批量任务能力。

服务仅监听 `127.0.0.1:8765`。Vercel 只托管静态前端，MCAP、视频、报告和
LeRobot 数据均保存在本机的 `web_data/jobs`。

LeRobot V3.0 转换器会按 MCAP schema 自动发现相机，不再依赖固定 Topic。单目、
双目及更多同步相机均会分别输出为 `observation.images.left`、
`observation.images.right` 或 `observation.images.camera_n`；双目帧按时间戳同步，
不同步的 episode 会被明确拒绝，避免生成左右错帧的数据集。

## 推荐安装方式

面向普通用户时使用“一次安装、登录后自动运行”：

- Linux：`./install_agent_linux.sh`（systemd 用户服务）
- Windows：`install_agent_windows.ps1`（当前用户计划任务）
- macOS：`install_agent_macos.command`（LaunchAgent）

卸载器只移除自启动注册，不删除程序、`.venv` 或 `web_data`：

- `uninstall_agent_linux.sh`
- `uninstall_agent_windows.ps1`
- `uninstall_agent_macos.command`

完整用户步骤见 [README_USER.md](README_USER.md)。

## 手动启动与诊断

```bash
./start_agent.sh
curl http://127.0.0.1:8765/api/health
```

Windows 和 macOS 分别保留 `start_agent_windows.bat` 与
`start_agent_macos.command` 作为故障恢复入口。

CORS 允许 `https://*.vercel.app`、localhost 和 `127.0.0.1` 页面从当前电脑
访问，并支持浏览器 Private Network 预检。服务不得改为监听 `0.0.0.0`。

`/api/health` 同时检查 Python、转换脚本、`ffmpeg` 和 `ffprobe`。三个系统都要求
FFmpeg 的可执行文件位于 `PATH`，路径可以包含空格或中文。

远程设备复制使用系统 `known_hosts` 校验 SSH 主机密钥，未知主机将被拒绝。首次连接前请通过可信渠道核对设备指纹，再将公钥加入当前用户的 `~/.ssh/known_hosts`；不要关闭主机密钥校验。远程命令日志只会写入该任务已授权的输出目录。

## Linux 分发包

```bash
chmod +x package_agent_linux.sh
./package_agent_linux.sh
```

打包默认排除 `.venv`、`web_data`、缓存、日志、Git 文件和临时任务数据。
