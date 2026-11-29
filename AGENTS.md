# AGENTS.md

## 协作入口

首次进入仓库或继续旧任务时，按以下顺序恢复上下文：

1. 读取 `AGENTS.md`，确认仓库级长期规则。
2. 读取 `tasks/TASKLIST.md`，定位与当前请求匹配的任务。
3. 读取对应 `tasks/context/<TASK_ID>.md`。
4. 按需读取 `docs/knowledge/README.md` 及相关知识文档。
5. 再进入代码、配置、测试文件。

用户提到“我们的任务”“上次那个”“继续”，或请求有歧义时，先看 `tasks/TASKLIST.md`
中 `in_progress` 的任务，再判断用户指的是什么。

开始一项跨会话的任务（设计讨论、多步实现、迁移）时，先在 `tasks/TASKLIST.md` 登记并建立
任务上下文；发生有意义的推进后，同一轮写回。长期稳定事实按 `docs/knowledge/README.md`
的维护规则提炼进知识库。

## 仓库约定

- 仓库公开。任务与知识文件不写账号 ID、本机用户名路径（用 `~` 代替）、`archive_id`、
  服务 label 等个人信息。
- 运行中的实例（配置、索引、日志、`status.json`）在安装目录，不在仓库中，见
  [工作原理 · 安装位置](docs/how-it-works.md#安装位置)。
- 测试：`/usr/bin/python3 -m unittest -v`。
