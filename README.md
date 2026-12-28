# Chat Media Vault

**把电脑上微信、QQ 多年积攒的图片、视频和文件，加密归档到你自己的百度网盘，为磁盘腾出空间。**

微信和 QQ 的附件常年累积，动辄占用几十 GB。Chat Media Vault 在后台把旧附件分批加密上传到你的百度网盘，并逐包取回核验；确认云端完好后，再按设定的天数清理本机原件。需要时可将附件恢复到原目录。

- **默认只备份**：开启本机清理后，才会删除超过保留期且已核验的原件。
- **只用你自己的网盘**：通过百度官方 bdpan 授权上传，不经过第三方服务器。
- **加密并逐包核验**：GnuPG AES-256 加密；每个包上传后取回、解密并逐个文件比对。
- **无人值守、可恢复**：定时运行，中断后续传；更换电脑后可恢复到原路径。

支持 macOS 版微信和 QQ；Windows 版通过 WSL [实验性支持](docs/windows.md)。只归档附件，不含聊天记录数据库。

## 快速开始（macOS）

需要 Python 3.9+、GnuPG 和百度官方 [bdpan](https://github.com/baidu-netdisk/bdpan-storage)（安装到 `~/.local/bin/bdpan`）。

```sh
brew install gnupg
git clone https://github.com/yintamaa/chat-media-vault.git
cd chat-media-vault
/usr/bin/python3 install.py
open -a Terminal "$HOME/Library/Application Support/ChatMediaArchive/authorize.command"
```

在终端确认百度官方安全提示并完成网页授权后，归档立即开始。首次访问微信、QQ 的附件目录时，macOS 可能询问是否允许访问其他 App 的数据。只在确定要归档这些附件时允许。后台每小时检查一次，每轮完成后间隔 7 天再运行。

如果访问被拒绝、中断或超时，后台会暂停自动重试。准备好后，运行安装目录中的 `dashboard.command`，点「重试访问」并处理系统提示。成功后恢复原计划。详见[macOS 目录访问](docs/how-it-works.md#macos-目录访问)。

## 常用操作

以下文件均位于安装目录 `~/Library/Application Support/ChatMediaArchive`，命令在该目录中执行。

| 操作 | 方式 |
| --- | --- |
| 查看进度 | 运行 `dashboard.command`，在浏览器中打开看板 |
| 立即检查或重试访问 | 运行 `dashboard.command`，点「立即运行」或「重试访问」 |
| 恢复附件 | 双击 `restore.command`，选择归档和目标位置 |
| 清理本机原件 | 在 `config.json` 中将 `local_retention_days` 设为 30 或 90 |
| 查看日志 | `run.log`、`error.log` |

## 保管好恢复密钥

附件包由本机生成的恢复密钥加密。更换电脑后要取回附件，需要以下任一方式：

- 在 `config.json` 中设置 `"baidu_passphrase_escrow": true`，由百度账号托管口令。能登录百度账号即可恢复，但能读取网盘文件的人也能解密。
- 运行 `rotate.py show-passphrase`，将输出的口令另行保管。

开启本机清理前，请先确认其中一种方式可用。

## 文档

- [工作原理](docs/how-it-works.md)：扫描范围、分包、上传核验、本机清理、停用
- [密钥与恢复](docs/recovery.md)：密钥备份、恢复到原路径、手动解包
- [看板与状态接口](docs/api.md)：`/api/status` 字段与接入方式
- [Windows（实验性）](docs/windows.md)

## 开发

运行 `/usr/bin/python3 -m unittest -v`。测试使用临时生成的附件和模拟网盘。
