# 密钥与恢复

## 恢复密钥

附件包由安装目录中的 `recovery.key` 加密。每轮归档开始前，程序会：

1. 生成一个 256 位随机口令，保存在 macOS 登录钥匙串（服务名 `io.github.yintamaa.chat-media-vault.recovery`，账户名为 `archive_id`）或 Windows DPAPI 中；
2. 用该口令加密 `recovery.key`，上传为云端归档目录中的 `recovery-key-auto-<版本>.gpg`；
3. 取回副本、校验 SHA-256、解密并与原件逐字节比对，通过后才处理附件。

单独运行密钥备份：`backup-key.command`。更换电脑后，取回这份密钥需要包装口令，有两种方式。

### 方式一：由百度账号托管口令

在 `config.json` 中加入 `"baidu_passphrase_escrow": true`，然后运行一次 `backup-key.command`。云端会多出 `recovery-key-auto-<版本>.passphrase`，其中是可直接使用的口令。**能读取这两个文件的人即可解密附件。** 程序会取回这两个文件，并用取回的口令解开取回的密钥，与原件比对。

将开关改回 `false` 只影响之后的上传，已托管的口令仍留在网盘中。

恢复时，从网盘下载这一对文件，然后执行：

```sh
umask 077
KEY="$(mktemp -d)/recovery.key"
PAIR="$HOME/Downloads/recovery-key-auto-实际版本"
gpg --batch --pinentry-mode loopback --passphrase-file "$PAIR.passphrase" --output "$KEY" --decrypt "$PAIR.gpg"
```

已开启托管的归档也可以直接用 `restore.py` 恢复，无需手动取回密钥。

### 方式二：自行保管口令

运行 `rotate.py show-passphrase`，将输出的口令另行保管。恢复时，下载 `recovery-key-auto-<版本>.gpg` 并执行 `gpg --output "$KEY" --decrypt <文件>`，按提示输入口令。

如果当前 Mac 的钥匙串中仍有该口令，也可以直接读取：

```sh
set -o pipefail
umask 077
KEY="$(mktemp -d)/recovery.key"
ARCHIVE_ID="替换为归档目录的 16 位编号"
/usr/bin/security find-generic-password -s io.github.yintamaa.chat-media-vault.recovery -a "$ARCHIVE_ID" -w |
  gpg --batch --pinentry-mode loopback --passphrase-fd 0 --output "$KEY" --decrypt "$HOME/Downloads/recovery-key-实际文件名.gpg"
```

旧版本中手工设置口令生成的云端文件，使用各自原来的口令。

## 恢复到微信、QQ 的原路径

双击安装目录中的 `restore.command`，选择当前百度账号下的归档，再选择原位置或下载目录。更换电脑时，请选择**原电脑的云端归档目录**。选择原位置前，建议先退出微信和 QQ。

也可以在终端执行。将目录名换成网盘「我的应用数据/bdpan」中的实际名称：

```sh
STATE="$HOME/Library/Application Support/ChatMediaArchive"
VAULT="ChatMediaArchive-替换为原归档编号"
# 按原目录结构恢复到单独目录
/usr/bin/python3 "$STATE/restore.py" --vault "$VAULT" --all --to "$HOME/Downloads/chat-restored"
# 补回原目录中缺失的附件
/usr/bin/python3 "$STATE/restore.py" --vault "$VAULT" --all --original
```

- 用 `--pack <包名>` 代替 `--all` 可只恢复一个包；未开启托管的归档需加 `--key <recovery.key 路径>`。
- 按云端创建时间从新到旧逐包下载和校验，中断后可重复执行。
- 相同文件跳过；同名但内容不同的文件保留现状并报告。无法解密或解包的损坏包会跳过并在最后列出。出现以上任一情况时，退出码为 2。
- macOS 与 Windows 的目录布局不同，跨平台恢复请用 `--to`。手机端和旧版客户端的目录布局不受支持。

恢复的内容为附件的相对路径、文件名、内容、权限位和修改时间。聊天记录数据库和登录状态不在归档内；在新装的客户端中显示历史会话，还需要对应的聊天记录。

## 恢复 v2 归档

v2 归档尚未启用，以下说明供启用后使用。v2 归档位于网盘「我的应用数据/bdpan/ChatMediaArchive」，同一百度账号下的所有电脑共用，按产品、账号、消息月份分目录。`restore.command` 的归档列表中会标注“v2”。

```sh
STATE="$HOME/Library/Application Support/ChatMediaArchive"
# 全部恢复到单独目录
/usr/bin/python3 "$STATE/restore.py" --vault ChatMediaArchive --all --to "$HOME/Downloads/chat-restored"
# 只补回 QQ 2025 年 5 月的语音
/usr/bin/python3 "$STATE/restore.py" --vault ChatMediaArchive --all --original --product qq --month 2025-05 --kind voice
```

- 筛选项：`--product`（`qq`、`wechat`）、`--account`（网盘中的账号目录名，如 `wxid-de72`）、`--month`（`2025-05`、`2025` 或 `undated`）、`--kind`（`image`、`video`、`file`、`voice`、`sticker`、`other`）。可以组合使用，也可以与 `--pack <包名>` 一起用。
- 密钥：依次尝试 `--key` 指定的密钥和 `keys/` 中托管的全部密钥，每台电脑的包用各自的密钥解开。
- 同一附件被归档过多次时，恢复最新一份。每个包先按清单核对大小和 SHA-256，再解包；不符的包跳过并在最后列出。
- `--original` 只恢复与本机平台相同的包，其他平台的包请用 `--to` 恢复到单独目录。

手动解开 v2 包只需 GnuPG：先用主密钥（`recovery.key`）解开 `.manifest`，得到 JSON 中的 `pack_key`，再用它解开同名 `.pack`：

```sh
set -o pipefail
KEY="${KEY:-$HOME/Library/Application Support/ChatMediaArchive/recovery.key}"
STEM="$HOME/Downloads/qq_2025-05_mac3f9a_p001"
PACK_KEY="$(gpg --batch --pinentry-mode loopback --passphrase-file "$KEY" --decrypt "$STEM.manifest" |
  /usr/bin/python3 -c 'import json,sys; print(json.load(sys.stdin)["pack_key"])')"
RESTORED="$(mktemp -d "$HOME/Downloads/chat-restore.XXXXXXXX")"
printf '%s\n' "$PACK_KEY" | gpg --batch --pinentry-mode loopback --passphrase-fd 0 --decrypt "$STEM.pack" |
  /usr/bin/tar -xz -C "$RESTORED"
```

包内路径为逻辑路径（QQ 自 `nt_data/` 起，微信自 `msg/` 起）。

## 手动解开单个包

从网盘下载 `.tar.gz.gpg` 包后，可独立解密到新目录。要查找某个附件所在的包，可在 `index.sqlite` 的 `files` 表中按 `path` 查询 `pack`。

```sh
set -o pipefail
PACKAGE="$HOME/Downloads/具体包名.tar.gz.gpg"
KEY="${KEY:-$HOME/Library/Application Support/ChatMediaArchive/recovery.key}"
RESTORED="$(mktemp -d "$HOME/Downloads/chat-restore.XXXXXXXX")"
gpg --batch --pinentry-mode loopback --passphrase-file "$KEY" --decrypt "$PACKAGE" | /usr/bin/tar -xz -C "$RESTORED"
```
