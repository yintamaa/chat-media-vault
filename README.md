# Chat Media Vault

在 macOS 上把 QQ 和微信的旧附件分批压缩、加密并归档到百度网盘。默认保留本机文件。归档只覆盖附件，聊天记录数据库不在备份范围内。

## 安装

需要 macOS、Python 3.9 或更新版本、GnuPG 及百度官方 bdpan 3.9.0。请按[百度网盘官方说明](https://github.com/baidu-netdisk/bdpan-storage)安装客户端到 `~/.local/bin/bdpan`。系统 Python 可通过 Apple Command Line Tools 安装（`xcode-select --install`），GnuPG 可通过 Homebrew 安装。

```sh
brew install gnupg
git clone https://github.com/yintamaa/chat-media-vault.git
cd chat-media-vault
/usr/bin/python3 install.py
open -a Terminal "$HOME/Library/Application Support/ChatMediaArchive/authorize.command"
```

## 归档与轮转

程序读取 QQ 的 Pic、Video、File、Emoji、Ptt 和微信的 msg/attach、msg/video、msg/file。创建或变更满 7 天的附件进入队列。归档保留容器内的相对路径，云端目录位于 我的应用数据/bdpan，目录名为 ChatMediaArchive- 加本机配置中的 archive_id。每个压缩包使用 GnuPG 对称加密。默认每包最多 64 MiB 原始数据或 1,000 个文件，超过 64 MiB 的单个附件单独打包，临时空间不足时留待重试。

安装位置为 `~/Library/Application Support/ChatMediaArchive`。首次运行 `rotate.py init` 生成本机配置和随机恢复密钥。请将 **recovery.key** 另存到自己的密码管理器或其他独立安全位置。换机恢复附件时需要该密钥。程序首次上传时用随机标记文件绑定专属云端目录；云端包长期保留。目录、密钥和索引均存放在仓库之外。

通过百度官方 bdpan 的网页授权登录目标账号。双击安装目录下的 `authorize.command`，阅读官方安全提示后在终端输入 yes。程序会打开授权页面。网页授权完成后回终端按回车，即可检查登录状态并立即启动归档。launchd 每小时检查一次。首次登录后开始归档，成功后间隔七天再运行。要立即运行，可执行以下命令。

```sh
STATE="$HOME/Library/Application Support/ChatMediaArchive"
launchctl kickstart "gui/$(id -u)/$(cat "$STATE/service-label")"
```

运行记录见安装目录中的 `run.log` 和 `error.log`。脚本的 `scan` 命令统计符合年龄条件的文件。已收到的包会回下载、比对 SHA-256、解密并逐个文件核验，成功后写入 `index.sqlite`。中断时程序在下次运行继续上传同一个未完成的包。

`config.json` 中的 `local_retention_days` 默认为 `null`（保留本机原件）。设为 90 或 30 后，后续归档会再次回下载对应云端包，校验包和本地文件，清理超过该天数且内容未变的本地原件。原应用中的旧附件此后可能需要手动恢复。修改保留时间前应单独保存恢复密钥。

## 把恢复密钥备份到百度网盘

授权后，在本机打开以下入口。网盘上的附件包共用一个恢复密钥，密钥只需备份一次。每次手动重做备份都会生成独立文件。

```sh
open -a Terminal "$HOME/Library/Application Support/ChatMediaArchive/backup-key.command"
```

在终端输入两次独立的长口令。程序用 GnuPG AES-256 加密本机的 `recovery.key`，把密文保存到同一网盘目录的 `recovery-key-时间-随机编号.gpg`。上传后会回下载、核对 SHA-256 并解密，与本机原密钥逐字节比对。终端显示校验成功和云端路径后，才算完成备份。独立口令请记住或另存于密码管理器；即使拥有网盘账号，遗失它也无法解开密钥副本。

**换机恢复**：从同一云端目录下载密钥副本和所需的附件包。在装有 GnuPG 的终端执行以下命令，将示例文件名换成下载的实际名称。GnuPG 会要求输入备份时设置的独立口令。

```sh
umask 077
KEYDIR="$(mktemp -d)"
KEY="$KEYDIR/recovery.key"
gpg --output "$KEY" --decrypt "$HOME/Downloads/recovery-key-实际文件名.gpg"
```

解密成功后，在下面的恢复命令中沿用这个 `KEY`。

## 恢复一个云端包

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
