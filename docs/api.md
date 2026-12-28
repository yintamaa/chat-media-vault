# 看板与状态接口

## 看板

运行安装目录中的 `dashboard.command`，浏览器会打开 `http://127.0.0.1:8765/`。看板显示归档进度、速度、预计完成时间，以及每个包在打包加密、上传和回读校验上的耗时。关闭终端即停止；用 `--port` 可更换端口。

进度和耗时由归档任务在运行中写入 `status.json`，升级后从下一轮归档开始显示。

## 读取状态

两种方式返回相同的 JSON：

- `GET http://127.0.0.1:8765/api/status`：看板运行期间可用。
- `rotate.py status`：无需启动看板，适合菜单栏工具和脚本。

大小以字节计，时长以秒计，时间为 Unix 时间戳。`schema` 为格式版本，当前为 1。

| 字段 | 内容 |
| --- | --- |
| `worker` | `state`：`running`、`idle`、`failed`、`interrupted`、`never`；`phase` 及中文名 `phase_label` |
| `progress` | 本轮附件总量、已归档量、剩余量和百分比；扫描完成前为 `null` |
| `speed` | 本轮最近 10 个包的速度 `bytes_per_second` 和预计剩余时间 `eta_seconds` |
| `current` | 正在处理的包：附件数、原始大小、已完成阶段的耗时 |
| `recent_packs` | 最近 30 个包的 `pack_seconds`、`upload_seconds`、`verify_seconds` 等 |
| `cloud` | 索引中各附件最新版本的数量、原始大小及所在包数。访问暂停时不读索引，各值为 `null` |
| `schedule` | 上次完成时间、下次运行时间、本机保留设置。`access_paused` 为真时等待手动重试，两项时间为 `null` |
| `error`、`error_log` | 最近一次失败原因和 `error.log` 末尾几行 |

状态只包含数量、大小、耗时和包名，不含密钥、口令或附件路径；错误信息中的路径会替换为「‹路径›」。同一台电脑上的其他账户也能读取状态。

`settings` 字段给出当前设置，目前只有 `concurrent_verify`。

## 控制接口

两个接口的请求头都需带 `Authorization: Bearer <令牌>`。令牌位于安装目录的 `dashboard-token`，仅当前用户可读。由 `dashboard.command` 打开的页面会自动带上令牌；直接输入地址打开的页面只能查看。

- `POST /api/run` 请求立即检查。macOS 目录访问暂停期间，用户主动点击才可发起一次重试。请求 60 秒内有效，检查成功才解除暂停。自动轮询只读状态，勿定时调用该接口。
- `POST /api/settings`：请求体为 JSON，如 `{"concurrent_verify": true}`，写入 `config.json`，从下一个包起生效。只接受 `concurrent_verify`，取值为 `true` 或 `false`。

服务只监听本机，拒绝 Host 不是 `127.0.0.1` 或 `localhost` 的请求，也不提供跨域访问。网页前端请通过自己的本地后端或 `rotate.py status` 接入。
