# 工作原理

## 扫描范围

程序读取 QQ 的 `Pic`、`Video`、`File`、`Emoji`、`Ptt`，以及微信的 `msg/attach`、`msg/video`、`msg/file`。最近一次变更已满 7 天的附件进入队列。`rotate.py scan` 可只读统计符合条件的附件。

## 分包与上传

1. **打包**：按产品（QQ、微信）、账号和消息月份分别攒包，每包最多 64 MiB 原始数据或 1,000 个文件，超过 64 MiB 的单个附件单独成包。月份取自附件路径，没有月份的归入 `undated`。包内路径为账号目录内的相对路径，macOS 与 Windows 一致。
2. **加密**：tar 流经 gzip（1 级）压缩后，由 GnuPG 以 AES-256 对称加密，每个包使用独立的随机密钥。同名的 `.manifest` 清单记录包密钥、每个附件的路径、类型、大小和 SHA-256，整体用恢复密钥 `recovery.key` 加密。聊天附件多为 JPG、PNG、MP4 等已压缩格式，压缩通常只能减小约 2%。
3. **上传与核验**：通过 bdpan 上传包和清单后重新下载，比对 SHA-256，用恢复密钥解开清单，再解密包并逐个文件核对大小和哈希。全部通过后才写入本机索引 `index.sqlite`。
4. **续传与重试**：打好的包先放入安装目录的 `queue/`，校验通过后才删除。中断时，下次运行先处理队列中剩余的包。上传或下载偶发失败时，间隔 10 秒和 30 秒各重试一次；授权失效不重试。临时空间不足或文件被占用的附件留待下次重试。

云端目录位于网盘的「我的应用数据/bdpan/ChatMediaArchive」，同一百度账号下的电脑共用，布局为 `data/<产品>/<账号>/<月份>/<产品>_<月份>_<设备>_p<序号>.pack`。账号目录只显示 ID 的前后各 4 位；设备编号保存在安装目录的 `device-id`，每台电脑只写入自己编号的文件。根目录的 `FORMAT` 标明格式版本，`keys/` 存放各电脑的恢复密钥副本，`devices/` 存放各电脑的绑定标记。云端包长期保留。完整设计见 [归档格式 v2](design/format-v2.md)。

此前的版本（v1）将包平铺在 `ChatMediaArchive-` 加 `archive_id` 的目录中。升级后的首轮运行会把全部附件按新格式重新归档，期间每小时检查一次并在中断处继续；v1 目录保留，仍可用 `restore.py` 恢复。

## 并发

上传期间，程序同时打包下一个包，省去每包约 15% 的打包等待。

打开看板「计划与设置」中的「边传边校验」开关（对应 `config.json` 中的 `concurrent_verify`），还会在上传下一个包的同时回读校验上一个包。切换后从下一个包起生效，无需重启任务。回读下载常常比上传更慢，但它与上传是否共用百度的限速因账号和时段而异，实际收益请在看板中对比开关前后的速度。该选项默认关闭。

两种方式下，包都只在回读校验通过后才写入索引；任一步骤失败时，已校验的包保留，其余包留在队列中等待下次运行。

## 安装位置

macOS 为 `~/Library/Application Support/ChatMediaArchive`，WSL 为 `~/.local/share/ChatMediaArchive`。配置、恢复密钥、索引和日志都在此目录，不在仓库中。首次安装时，`rotate.py init` 生成配置和随机恢复密钥。

macOS 上，后台任务由专属的 Chat Media Vault.app 执行，以便系统把访问其他应用数据的权限归属到它。launchd 每小时检查一次，每轮成功后间隔 7 天再运行。

## macOS 目录访问

每次归档都要读取微信和 QQ 的附件目录。根据 [Apple 的说明](https://developer.apple.com/videos/play/wwdc2023/10053/?time=1170)，弹窗中允许访问其他 App 的数据只在该进程运行期间有效。进程退出后，下次实际扫描可能再次询问。

定时任务列目录或检查附件目录时遇到权限拒绝、中断或超时，会在本机安装目录留下 `access-paused` 标记。后续每小时检查和看板轮询都跳过归档盘与聊天目录，不再申请访问。未完成的归档不会计为成功。断盘、卷 UUID 不符或网盘故障本身不会设置该标记。

确认归档盘已连接，运行安装目录中的 `dashboard.command`，点「重试访问」并在场处理系统提示。只放行一次检查，成功后恢复原计划。失败时仍暂停。直接用 `launchctl kickstart` 不会解除暂停。无需重新登录网盘或重启迁移。

如果需要无人值守归档，可以自行在「系统设置 → 隐私与安全性 → 完全磁盘访问权限」中添加 `~/Library/Application Support/ChatMediaArchive/Chat Media Vault.app`。点「+」后按 ⇧⌘G 可粘贴路径。该权限覆盖其他应用的私有文件，范围大于聊天附件，参见 [Apple 的权限说明](https://support.apple.com/zh-cn/guide/mac-help/mchl211c911f/mac)。不想扩大权限时，可在归档时手动确认。不要给终端或通用 Python 解释器添加此权限。

## 本机清理

`config.json` 中的 `local_retention_days` 默认为 `null`，即保留全部本机原件。设为 30 或 90 等不小于 7 的天数后，超过该天数、已归档且内容未变的本机原件会被删除，分两处进行：

- **边传边清**：每个包回读核验通过后，立即删除其中超过保留天数的原件。这个包刚被完整下载并逐个文件比对过，无需再查云端；长时间归档时空间会逐步释放。
- **轮末清理**：每轮结束时，处理此前各轮归档、如今才超过保留天数的原件。删除前先列出相关的云端目录，确认每个包及其清单仍然存在、大小与核验时记录的一致，再随机抽取 2 个包完整下载并比对 SHA-256。

表情（QQ 的 `Emoji` 目录，含收藏表情、表情商店表情、基础表情和收到的表情）是 QQ 持续使用的素材库，删除会使表情面板缺图，因此只归档、不清理；QQ 的 `global` 目录存放 QQ 自身的共享资源，同样不清理。两处删除前都会核对本机文件的大小、时间和 SHA-256 与归档时一致；之后被修改过的文件不会删除，会作为新附件重新归档。清理以 v2 索引为依据。

某个包或清单在云端缺失、大小不符或抽查时内容不符，它对应的本机文件一律保留，并从索引中移除，下一轮重新归档；抽查不符时，本轮不删除任何文件。若这个包里有附件的本机原件此前已被清理，这些附件无法再恢复，会记入 `index.sqlite` 的 `lost_files` 表，并在错误信息中给出数量。

清理后，微信、QQ 中的旧附件需要从归档恢复，因此开启前请先确认[恢复密钥](recovery.md#恢复密钥)可用。

## 停用定时任务

```sh
STATE="$HOME/Library/Application Support/ChatMediaArchive"
LABEL="$(cat "$STATE/service-label")"
launchctl bootout "gui/$(id -u)/$LABEL"
rm "$HOME/Library/LaunchAgents/$LABEL.plist"
```

停用后仍需保存恢复密钥，以便取回已上传的附件。

## macOS 外置盘

只迁移工作目录时，保留本机安装入口、锁、设备标识、配置和密钥。暂停正在同步的任务，在没有待传包、没有待处理的旧版 pending 且持有归档锁时复制已有 index.sqlite，验证文件摘要、SQLite 完整性和索引条数，建立同卷的 queue 目录。在安装目录新建 storage.json，例如

```json
{
  "volume": "/Volumes/ArchiveDrive",
  "uuid": "替换为该卷的 VolumeUUID",
  "workspace": "ApplicationData/ChatMediaVault/本机目录",
  "sources": {}
}
```

volume 是实际挂载点，uuid 从 diskutil info -plist 读取。workspace 和每个来源目录均相对于该卷。每台电脑独立使用自己的工作目录。macOS 可能把同一设备号分配给新插入的同名盘。程序在打开工作目录和定位附件时重新读取卷 UUID。挂载点、卷 UUID、目录或既有索引检查失败时，任务会停止并提示重新挂载。首次访问可移动宗卷可能需要本人确认。macOS 后台任务在主线程列出工作目录和附件目录时，单次读取等待 45 秒仍未返回就报错并释放锁。出现「等待手动重试」时请按上文的[目录访问说明](#macos-目录访问)恢复。该时限不用于打包、上传、回读或删除文件。索引、暂存包及验证用临时目录随盘移动，定时任务、运行日志、授权及恢复密钥留在本机。不要运行中拔盘。

sources 为空时从原位置读附件。仅在客户端验证通过后，按产品加入 com.tencent.qq 或 com.tencent.xinWeChat。普通目录使用保留原容器相对结构的外置基目录。每个来源必须覆盖该产品全部账号和附件类型。示例中若 com.tencent.qq 对应 Media/Chat/QQ/.history，则扫描 Media/Chat/QQ/.history/com.tencent.qq/Data/Library/Application Support/QQ 下的账号。恢复到原位、清理和取包使用同一物理根，路径内部仍拒绝符号链接。不要将普通下载目录作为归档来源。

迁移前关闭对应客户端，保留原件并核对文件内容。设备号、inode 和 ctime 在跨卷后会变，已经归档的文件仅在新文件与旧索引的 SHA-256 一致时才能更新签名，避免重复上传。确认客户端重启后仍能读写，并用 scan 检查两类来源。回退前停用任务，将最新索引和队列同步回原目录，恢复客户端目录后再撤销配置。不要用过期的空索引替代当前索引。

### 客户端无法直接读取外置目录时

下载路径只决定应用明示的文件保存位置。先重启并在本人登录后验证客户端对目标目录的访问。如果原始应用不能访问链接目标，保留原目录。不要修改应用签名或关闭沙盒。

受支持的另一个来源是已准备好的 APFS 稀疏捆绑磁盘映像。每个应用使用独立映像。外置盘和映像各有一个 UUID，均须核对。下面是 storage.json 中 sources 字段的混合配置示例。

```json
{
  "com.tencent.qq": "Media/Chat/QQ/.history",
  "com.tencent.xinWeChat": {
    "image": "Media/Chat/WeChat/WeChat-Media.sparsebundle",
    "uuid": "替换为映像中 APFS 卷的 VolumeUUID"
  }
}
```

映像的固定挂载点为 `~/Library/Containers/<应用标识>/Data/Documents/.ChatMediaVolume`，预先建立的空目录须属于对应应用。映像中的 `History/<应用标识>/` 保留容器的相对结构。只在映像挂载、数据已复制并核验、客户端读写通过后切换附件目录和归档来源。聊天数据库和登录信息留在原处。命令只管理已准备好的映像，不会替你创建、复制或删除聊天数据。

重启或重新插入外置盘后先执行挂载，再打开客户端。拔盘前正常退出使用映像的客户端，等待归档结束，执行卸载后再从 Finder 弹出外置盘。挂载和卸载由用户手动发起，没有新增登录项。

```sh
cd "$HOME/Library/Application Support/ChatMediaArchive"
/usr/bin/python3 -B media_volume.py mount
/usr/bin/python3 -B media_volume.py status
# 仅在准备拔盘时执行
/usr/bin/python3 -B media_volume.py eject
```

映像被挂在其他位置、挂载点已有数据、卷 UUID 不符或卸载时应用仍在运行，先核对实际状态再试。遇到本机新增文件应先单独保留并比对，禁止覆盖。重挂后设备号可能改变。首次扫描遇到只有设备号变化的外置附件，会重新核对内容和原索引摘要，匹配后更新签名，避免重复上传。
