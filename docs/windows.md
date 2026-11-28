# Windows（实验性）

百度官方 bdpan 暂不支持原生 Windows，因此 Windows 版在 WSL 中运行，经 `/mnt` 读取微信 4.x 和 QQ NT 的附件。该方式尚未在真实 Windows 环境中验证，开启本机清理前请先完成一次恢复演练。

## 安装

需要 Windows 10 或 11 并已安装 WSL（在 PowerShell 中执行 `wsl --install`）。在 WSL 终端中按[百度官方说明](https://github.com/baidu-netdisk/bdpan-storage)将 bdpan 安装到 `~/.local/bin/bdpan`，然后执行：

```sh
sudo apt install -y gnupg git python3
git clone https://github.com/yintamaa/chat-media-vault.git
cd chat-media-vault
/usr/bin/python3 install.py
~/.local/share/ChatMediaArchive/authorize.command
```

## 与 macOS 的差异

- **安装目录**：`~/.local/share/ChatMediaArchive`。其他文档中的 macOS 路径在 Windows 上都对应这里，命令均在 WSL 终端中执行。
- **数据目录**：安装时读取 Windows 的「文档」和「下载」文件夹，写入 `windows.json`，默认在「文档」中查找 `xwechat_files` 和 `Tencent Files`。如已把微信或 QQ 的存储位置移到其他盘，请将 `wechat` 或 `qq` 改为包含上述文件夹的目录，使用 WSL 路径格式，如 `/mnt/d/WeChatData`。
- **定时任务**：注册为 Windows 计划任务 `ChatMediaVault-<archive_id>`，名称记录在 `service-label` 中，登录 Windows 期间每小时检查一次。
- **口令保存**：恢复密钥的包装口令由 Windows DPAPI 绑定当前账户，保存为 `passphrase-<archive_id>.dpapi`。重装系统或更换电脑后无法再解开，请用 `rotate.py show-passphrase` 导出另存，或开启百度账号托管。

## 常用命令

```sh
STATE=~/.local/share/ChatMediaArchive
schtasks.exe /Run /TN "$(cat "$STATE/service-label")"          # 立即运行
schtasks.exe /Delete /TN "$(cat "$STATE/service-label")" /F    # 停用定时任务
```
