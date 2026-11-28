# Chat Media Vault

**把电脑上微信、QQ 多年积攒的图片、视频和文件，加密归档到你自己的百度网盘，为磁盘腾出空间。**

电脑提示磁盘空间不足，排查到最后，占用最多的往往是微信和 QQ：多年的群聊图片、视频和转发文件堆积在应用数据目录中，动辄几十 GB。直接删除可能丢失日后需要的资料，手动整理又难以下手，应用自带的清理功能也无法区分哪些文件还有用。

Chat Media Vault 在后台把旧附件分批加密并上传到你的百度网盘，每个包都会重新下载并核验。云端副本确认完好后，再按你设定的天数清理本机原件。需要时，可将附件恢复到微信、QQ 原来的目录。

- **腾出空间**：可设定 30 天、90 天等保留期，超过保留期且云端已核验的附件从本机清理。默认只备份，不删除任何本机文件。
- **数据只存放在你自己的网盘**：通过百度官方 bdpan 网页授权上传，不经过任何第三方服务器。
- **加密存储**：每个包使用 GnuPG 对称加密。默认配置下，网盘中只有密文。
- **逐包核验**：上传后重新下载、比对 SHA-256、解密并逐个文件核对，确认无误才记入索引。
- **恢复到原路径**：按应用和聊天账号目录重建，支持全部恢复或单包恢复，更换电脑后同样可以取回。
- **无人值守**：安装后由 macOS launchd 或 Windows 计划任务定时运行，中断后从未完成的包继续上传。

支持 macOS 版微信和 QQ。Windows 版微信 4.x 和 QQ NT 通过 WSL [实验性支持](#在-windows-上使用实验性)。归档只覆盖附件，聊天记录数据库不在备份范围内。

## 在 macOS 上安装

需要 macOS、Python 3.9 或更新版本、GnuPG 及百度官方 bdpan 3.9.0。请按[百度网盘官方说明](https://github.com/baidu-netdisk/bdpan-storage)安装客户端到 `~/.local/bin/bdpan`。系统 Python 可通过 Apple Command Line Tools 安装（`xcode-select --install`），GnuPG 可通过 Homebrew 安装。

```sh
brew install gnupg
git clone https://github.com/yintamaa/chat-media-vault.git
cd chat-media-vault
/usr/bin/python3 install.py
open -a Terminal "$HOME/Library/Application Support/ChatMediaArchive/authorize.command"
```

## 在 Windows 上使用（实验性）

百度官方 bdpan 暂不支持原生 Windows，因此 Windows 版在 WSL 中运行，经 `/mnt` 读取微信 4.x 和 QQ NT 的附件。该方式尚未在真实 Windows 环境中验证。开启本机清理前，请先完成一次恢复演练。

需要 Windows 10 或 11 并已安装 WSL（在 PowerShell 中执行 `wsl --install`，默认安装 Ubuntu）。在 WSL 终端中按[百度网盘官方说明](https://github.com/baidu-netdisk/bdpan-storage)将 bdpan 安装到 `~/.local/bin/bdpan`，然后执行：

```sh
sudo apt install -y gnupg git python3
git clone https://github.com/yintamaa/chat-media-vault.git
cd chat-media-vault
/usr/bin/python3 install.py
~/.local/share/ChatMediaArchive/authorize.command
```

安装程序读取 Windows 的「文档」和「下载」文件夹，写入 `~/.local/share/ChatMediaArchive/windows.json`，并默认在「文档」中查找 `xwechat_files` 和 `Tencent Files`。如已在微信或 QQ 设置中更改存储位置（例如移到 D 盘），请将 `wechat` 或 `qq` 改为包含上述文件夹的目录，并使用 WSL 路径格式，如 `/mnt/d/WeChatData`。

后台任务注册为 Windows 计划任务 `ChatMediaVault-<archive_id>`，名称记录在安装目录的 `service-label` 中，登录 Windows 期间每小时检查一次。恢复密钥的包装口令通过 Windows 数据保护接口（DPAPI）绑定当前 Windows 账户，保存在安装目录的 `passphrase-<archive_id>.dpapi` 中。重装系统或更换电脑后，DPAPI 无法再解开该文件。请运行 `~/.local/share/ChatMediaArchive/rotate.py show-passphrase` 并另行保管输出的口令，或开启下文的百度账号托管。

下文命令中的 `$HOME/Library/Application Support/ChatMediaArchive` 在 Windows 上对应 `~/.local/share/ChatMediaArchive`，均在 WSL 终端中执行。立即运行归档和停用定时任务分别使用以下命令：

```sh
STATE=~/.local/share/ChatMediaArchive
schtasks.exe /Run /TN "$(cat "$STATE/service-label")"
schtasks.exe /Delete /TN "$(cat "$STATE/service-label")" /F
```

## 归档与轮转

程序读取 QQ 的 Pic、Video、File、Emoji、Ptt 和微信的 msg/attach、msg/video、msg/file。创建或变更满 7 天的附件进入队列。归档保留容器内的相对路径，云端目录位于 我的应用数据/bdpan，目录名为 ChatMediaArchive- 加本机配置中的 archive_id。每个压缩包使用 GnuPG 对称加密。默认每包最多 64 MiB 原始数据或 1,000 个文件，超过 64 MiB 的单个附件单独打包，临时空间不足时留待重试。

安装位置为 `~/Library/Application Support/ChatMediaArchive`。首次运行 `rotate.py init` 生成本机配置和随机恢复密钥。换机恢复附件时需要该密钥；可按下文配置百度账号托管口令，或独立保管口令。程序首次上传时用随机标记文件绑定专属云端目录；云端包长期保留。目录、密钥和索引均存放在仓库之外。

通过百度官方 bdpan 的网页授权登录目标账号。双击安装目录下的 `authorize.command`，阅读官方安全提示后在终端输入 yes。程序会打开授权页面。网页授权完成后回终端按回车，即可检查登录状态并立即启动归档。后台由专属的 Chat Media Vault.app 执行。macOS 首次询问是否允许读取其他应用的数据时，请确认 QQ 和微信附件访问权限。launchd 每小时检查一次。首次登录后开始归档，成功后间隔七天再运行。要立即运行，可执行以下命令。

```sh
STATE="$HOME/Library/Application Support/ChatMediaArchive"
launchctl kickstart "gui/$(id -u)/$(cat "$STATE/service-label")"
```

运行记录见安装目录中的 `run.log` 和 `error.log`。脚本的 `scan` 命令统计符合年龄条件的文件。已收到的包会回下载、比对 SHA-256、解密并逐个文件核验，成功后写入 `index.sqlite`。中断时程序在下次运行继续上传同一个未完成的包。

`config.json` 中的 `local_retention_days` 默认为 `null`（保留本机原件）。设为 90 或 30 后，后续归档会再次回下载对应云端包，校验包和本地文件，清理超过该天数且内容未变的本地原件。原应用中的旧附件此后可能需要手动恢复。开启本地清理前应验证所选的密钥恢复方式。

## 看板与 UI 接入

看板展示归档进度、当前速度、预计完成时间、当前阶段，以及每个包在打包加密、上传和回读校验上各用了多久，便于判断瓶颈所在。启动方式：

```sh
"$HOME/Library/Application Support/ChatMediaArchive/dashboard.command"
```

程序会在浏览器中打开 `http://127.0.0.1:8765/`，关闭终端即停止。可用 `--port` 更换端口。Windows 上在 WSL 中运行 `~/.local/share/ChatMediaArchive/dashboard.command`。进度和耗时由归档任务在运行中写入 `status.json`，升级后从下一轮归档开始显示。

其他界面（菜单栏工具、脚本、自建前端）可通过以下两种方式读取同一份状态：

- `GET http://127.0.0.1:8765/api/status`：看板运行期间可用，返回 JSON。
- `rotate.py status`：不需要启动看板，直接输出相同的 JSON。

字段的大小单位为字节，时长单位为秒，时间为 Unix 时间戳。`schema` 为格式版本，当前为 1。

| 字段 | 内容 |
| --- | --- |
| `worker` | `state` 取值为 `running`、`idle`、`failed`、`interrupted`、`never`；`phase` 为当前阶段，`phase_label` 为中文名称 |
| `progress` | 本轮扫描到的附件总量、已归档量、剩余量和百分比；尚未扫描时为 `null` |
| `speed` | 按最近 10 个包计算的速度 `bytes_per_second` 和预计剩余时间 `eta_seconds` |
| `current` | 正在处理的包：附件数、原始大小、已完成阶段的耗时 |
| `recent_packs` | 最近 30 个包的 `pack_seconds`、`upload_seconds`、`verify_seconds` 等 |
| `cloud` | 索引中各附件最新版本的数量、原始大小及所在包数；同一附件的旧版本包仍保留在网盘，不计入 |
| `schedule` | 上次完成时间、下次运行时间和本机保留设置 |
| `error`、`error_log` | 最近一次失败原因和 `error.log` 末尾几行 |

状态中只有数量、大小、耗时和包名，不含密钥、口令或附件路径，错误信息中的路径会被替换为「‹路径›」。看板只监听本机地址，同一台电脑上的其他账户也能读取状态。

`POST /api/run` 可请求立即运行，请求头需带 `Authorization: Bearer <令牌>`。令牌保存在安装目录的 `dashboard-token` 文件中，仅当前用户可读；`dashboard.command` 打开的页面会自动带上令牌，直接访问地址打开的页面只能查看，不能触发运行。服务拒绝 Host 不是 `127.0.0.1` 或 `localhost` 的请求，也不提供跨域访问；网页前端请通过自己的本地后端或 `rotate.py status` 接入。

## 把恢复密钥备份到百度网盘

每轮归档会先备份恢复密钥。程序自动生成 256 位随机口令，保存在 macOS 登录钥匙串中，服务名为 `io.github.yintamaa.chat-media-vault.recovery`，账户名为云端目录尾部的 `archive_id`。随后用口令加密 `recovery.key` 并上传至同一归档目录的 `recovery-key-auto-….gpg`。每轮从云端取回副本、校验 SHA-256、解密并与原件逐字节比对，成功后才开始处理本轮附件。同一归档、密钥和口令始终复用相同的密文；中断后可以重试。

要立即单独运行密钥备份，可执行：

```sh
"$HOME/Library/Application Support/ChatMediaArchive/backup-key.command"
```

### 以百度账号作为唯一恢复凭据

在本机 `config.json` 加入布尔配置 `"baidu_passphrase_escrow": true`，然后运行一次上面的密钥备份命令。之后每轮归档会自动维护云端的一对同名文件：

- `recovery-key-auto-<版本>.gpg` 保存加密后的附件恢复密钥。
- `recovery-key-auto-<版本>.passphrase` 保存可直接使用的解密口令。**能读取这两个文件的人可以解密附件。**

程序上传后会重新下载这两个文件，用下载的口令解开下载的密钥副本，并与本机原件比对。换机时登录同一百度账号，下载这一对文件及所需附件包，即可执行：

```sh
umask 077
KEYDIR="$(mktemp -d)"
KEY="$KEYDIR/recovery.key"
PAIR="$HOME/Downloads/recovery-key-auto-实际版本"
gpg --batch --pinentry-mode loopback --passphrase-file "$PAIR.passphrase" --output "$KEY" --decrypt "$PAIR.gpg"
```

托管使用明确开启的配置；旧安装及省略该字段的配置继续使用本机钥匙串。将开关设回 false 只影响后续上传，已经托管的口令仍在网盘中。

### 仅使用本机钥匙串的归档

换机时需能取回相应口令，可在「钥匙串访问」中按上述服务名和账户名查找并另行备份。旧版手工口令生成的云端文件使用各自原来的口令。

从百度网盘下载密钥副本后，如当前 Mac 的登录钥匙串中已有对应口令，可在终端执行：

```sh
set -o pipefail
umask 077
KEYDIR="$(mktemp -d)"
KEY="$KEYDIR/recovery.key"
ARCHIVE_ID="替换为对应目录的16位编号"
/usr/bin/security find-generic-password -s io.github.yintamaa.chat-media-vault.recovery -a "$ARCHIVE_ID" -w |
  gpg --batch --pinentry-mode loopback --passphrase-fd 0 --output "$KEY" --decrypt "$HOME/Downloads/recovery-key-实际文件名.gpg"
```

如已从独立备份取回口令，可直接用 `gpg --output "$KEY" --decrypt "$HOME/Downloads/recovery-key-实际文件名.gpg"` 并在 GnuPG 的提示中输入。解密成功后，在下面的附件恢复命令中沿用这个 `KEY`。

## 恢复到微信、QQ 的原路径

适用于使用上述目录布局的 macOS 和 Windows 版微信、QQ。每位用户授权自己的百度账号；从新电脑恢复时，选取**原电脑的云端归档目录**。恢复程序按归档内保存的应用、聊天账号子目录和文件名重建路径。macOS 与 Windows 的目录布局不同，跨平台恢复时请使用 `--to` 恢复到单独目录。旧版应用使用的其他目录布局以及手机端不在当前支持范围。

安装后，可直接双击安装目录中的 **restore.command**，从当前百度账号的归档中选择一个，再选择原位置或下载目录。也可以在终端使用下面的命令。

先下载到一个单独目录检查，或退出微信和 QQ 后选择原位置恢复。将示例中的目录名换成网盘「我的应用数据/bdpan」里的实际目录名：

```sh
STATE="$HOME/Library/Application Support/ChatMediaArchive"
VAULT="ChatMediaArchive-替换为原归档编号"
# 保留原目录结构，恢复到单独目录
/usr/bin/python3 "$STATE/restore.py" --vault "$VAULT" --all --to "$HOME/Downloads/chat-restored"
# 补回当前 macOS 用户 ~/Library/Containers 里的缺失附件
/usr/bin/python3 "$STATE/restore.py" --vault "$VAULT" --all --original
```

可用 `--pack chat-实际包名.tar.gz.gpg` 代替 `--all`。已开启口令托管的归档可直接从网盘恢复；其他归档加 `--key "/恢复密钥的路径/recovery.key"`。每次只下载、认证并处理一个包。全部恢复时按包的云端创建时间从新到旧处理；同一路径有多个历史版本时可用单包恢复到单独目录查看。相同文件跳过，内容不同的同名文件保留并报告（退出码 2）。中断后可重复执行。

恢复范围是普通附件文件的**相对路径、文件名、内容**。新生成的包还保存普通 Unix 权限位和纳秒修改时间；旧包使用创建时记录的 0600 权限及秒级修改时间。文件夹属性、ACL、扩展属性、聊天数据库及应用登录状态不在归档内。在新安装的客户端显示历史会话还需要对应的聊天记录。

## 手动解开单个包

从百度网盘将指定的 `.tar.gz.gpg` 包下载到本机。以下命令把内容恢复到一个新建的独立目录。将 PACKAGE 换成下载文件的实际路径。可以用 `sqlite3` 打开本机的 `index.sqlite`，在 `files` 表中按附件路径 `path` 查对应包名 `pack`。每个包也可以独立解密并列出内容。

```sh
PACKAGE="$HOME/Downloads/具体包名.tar.gz.gpg"
KEY="${KEY:-$HOME/Library/Application Support/ChatMediaArchive/recovery.key}"
RESTORED="$(mktemp -d "$HOME/Downloads/chat-restore.XXXXXXXX")"
set -o pipefail
gpg --batch --pinentry-mode loopback --passphrase-file "$KEY" --decrypt "$PACKAGE" | /usr/bin/tar -xz -C "$RESTORED"
```

## 本地验证

在仓库根目录运行 `/usr/bin/python3 -m unittest -v`。测试使用临时生成的附件和模拟网盘，覆盖上传中断后重试、加密包解密、内容校验和本地保留规则。要只读统计本机符合归档条件的附件，运行 `/usr/bin/python3 rotate.py scan`。

## 停用定时任务

```sh
STATE="$HOME/Library/Application Support/ChatMediaArchive"
LABEL="$(cat "$STATE/service-label")"
launchctl bootout "gui/$(id -u)/$LABEL"
rm "$HOME/Library/LaunchAgents/$LABEL.plist"
```

停用后请继续保存恢复密钥，以便取回已上传的附件。
