# 工作原理

## 扫描范围

程序读取 QQ 的 `Pic`、`Video`、`File`、`Emoji`、`Ptt`，以及微信的 `msg/attach`、`msg/video`、`msg/file`。最近一次变更已满 7 天的附件进入队列。`rotate.py scan` 可只读统计符合条件的附件。

## 分包与上传

1. **打包**：每包最多 64 MiB 原始数据或 1,000 个文件，超过 64 MiB 的单个附件单独成包。包内保留附件在应用数据目录中的相对路径。
2. **加密**：tar 流经 gzip（1 级）压缩后，由 GnuPG 以 AES-256 对称加密。聊天附件多为 JPG、PNG、MP4 等已压缩格式，压缩通常只能减小约 2%。
3. **上传与核验**：通过 bdpan 上传后重新下载，比对 SHA-256，再解密并逐个文件核对大小和哈希。全部通过后才写入本机索引 `index.sqlite`。
4. **续传与重试**：打好的包先放入安装目录的 `queue/`，校验通过后才删除。中断时，下次运行先处理队列中剩余的包。上传或下载偶发失败时，间隔 10 秒和 30 秒各重试一次；授权失效不重试。临时空间不足或文件被占用的附件留待下次重试。

云端目录位于网盘的「我的应用数据/bdpan」，名称为 `ChatMediaArchive-` 加本机 `config.json` 中的 `archive_id`。首次上传时，程序用随机标记文件绑定该目录。云端包长期保留。

## 并发

上传期间，程序同时打包下一个包，省去每包约 15% 的打包等待。

打开看板「计划与设置」中的「边传边校验」开关（对应 `config.json` 中的 `concurrent_verify`），还会在上传下一个包的同时回读校验上一个包。切换后从下一个包起生效，无需重启任务。回读下载常常比上传更慢，但它与上传是否共用百度的限速因账号和时段而异，实际收益请在看板中对比开关前后的速度。该选项默认关闭。

两种方式下，包都只在回读校验通过后才写入索引；任一步骤失败时，已校验的包保留，其余包留在队列中等待下次运行。

## 安装位置

macOS 为 `~/Library/Application Support/ChatMediaArchive`，WSL 为 `~/.local/share/ChatMediaArchive`。配置、恢复密钥、索引和日志都在此目录，不在仓库中。首次安装时，`rotate.py init` 生成配置和随机恢复密钥。

macOS 上，后台任务由专属的 Chat Media Vault.app 执行，以便系统把访问其他应用数据的权限归属到它。launchd 每小时检查一次，每轮成功后间隔 7 天再运行。

## 本机清理

`config.json` 中的 `local_retention_days` 默认为 `null`，即保留全部本机原件。设为 30 或 90 等不小于 7 的天数后，每轮归档会再次下载对应的云端包并校验，然后删除超过该天数且内容未变的本机原件。清理后，微信、QQ 中的旧附件需要从归档恢复，因此开启前请先确认[恢复密钥](recovery.md#恢复密钥)可用。

## 停用定时任务

```sh
STATE="$HOME/Library/Application Support/ChatMediaArchive"
LABEL="$(cat "$STATE/service-label")"
launchctl bootout "gui/$(id -u)/$LABEL"
rm "$HOME/Library/LaunchAgents/$LABEL.plist"
```

停用后仍需保存恢复密钥，以便取回已上传的附件。
