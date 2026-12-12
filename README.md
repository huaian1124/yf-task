# yf-task

把一个任务拆成有输入、产物和检查的单元，用工作图组织依赖和并行，在单元内循环修正。每次只重跑失败单元。需要公开发布、写入正式数据等难以逆转的动作时，由用户批准。

v0.5.0 新增 `--require-hashes 项目目录`。需要逐项文件核验时，缺少摘要、文件不符或越界都会退回。它与 `--verify-evidence` 二选一，原命令行为不变。同一次检查多次引用同一文件只读取一次，下次事件或恢复时重新核验。

从 v0.4.1 起，JSON 重复字段和矛盾的续跑状态会被拒绝。启用 --verify-evidence 后，续跑会复验已通过单元标注的文件哈希。若旧状态缺少证据索引，请保留旧文件，用原计划和完整事件重放到新路径。普通文字证据仍需人工核实。

## 安装

在 [GitHub Releases](https://github.com/huaian1124/yf-task/releases) 下载相应的 ZIP。技能入口为 [yf-task/SKILL.md](yf-task/SKILL.md)。

| 平台 | 安装和调用 |
| --- | --- |
| 豆包工作电脑版 | 在「插件·技能·伙伴 → 技能 → 添加 → 上传技能」选择 `yf-task-Doubao.zip`，在任务里选用 `yf-task`。[豆包工作技能帮助](https://www.doubao.com/work/docs/zh-cn/articles/081010973544) |
| DeepSeek Harness | 将 `yf-task-Project.zip` 解压到选定项目的根目录，确认 `.agents/skills/yf-task/SKILL.md` 存在，开新会话调用 `yf-task`。[DeepSeek Harness 技能发现](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/subsystems/skills.md) |
| WorkBuddy | 在「专家·技能·连接器 → 技能 → 添加技能 → 上传技能」选择 `yf-task-WorkBuddy.zip`。在新任务选择 `yf-task`。[WorkBuddy 导入示例](https://developer.cloud.tencent.com/article/2721267) |
| Antigravity | 将 `yf-task-Project.zip` 解压到打开的项目根目录，在新会话输入 `/yf-task`。[Antigravity Agent Skills 文档](https://antigravity.google/docs/skills/) |

在 Codex 中也可使用项目 ZIP，并用 `$yf-task` 调用。其他兼容 [Agent Skills](https://agentskills.io/specification) 的宿主可安装源码中的 `yf-task/` 目录。

## 使用

- 先出方案。说「用 yf-task 整理这四份记录，验证每份条数和合并结果」。
- 直接开工。说「用 yf-task 直接执行。整理这四份记录，逐份核对条数，再合并」。

每个任务需要定义自己的检查。随包的 `scripts/check_run.py` 可用 Python 3.10 或更新版本审计 JSON 运行记录。并行隔离、命令运行和写入权限由宿主提供。[工作流、记录示例和状态](yf-task/references/workflow.md)

工作流借鉴了 Antigravity 的开工前追问与确认、执行中只读旁问、分支恢复与复盘、团队分工。它们分别落实为范围卡点、单元审计、可恢复轨迹和独立验收。入口按需加载流程，执行时合并独立读取，验收记录每层耗时和证据。[原帖](https://x.com/feishutoday/status/2130931873702682764) · [Antigravity 命令](https://antigravity.google/docs/slash-commands/) · [Agent Skills 分层加载](https://github.com/agentskills/agentskills/blob/main/docs/client-implementation/adding-skills-support.mdx)

### 调用开销

- 单次审计用 `--compact` 读取完整结果，或用 `--summary-report 新报告.json` 只读状态计数、反馈数和报告哈希。需要派发或修正时回读对应证据。报告路径须是已有目录下的新文件，所在文件系统须支持硬链接。
- 连续批次用 `--stream --delta` 查看变化，只需要最后的完整快照时用 `--stream --final-only`。
- 跨调用用 `--state` 续跑，带 SHA-256 的证据可用 `--verify-evidence` 核对。

### 分层测试

开发时先运行规则快检，变更命令行、持久化或证据时运行 CLI 回归，发布前从解包后的入口验收。各层的单项计时使用 `--durations 0`（Python 3.12 或更新版本）。

```bash
python -B -m unittest discover -s tests -p test_check_run.py --durations 0
python -B -m unittest discover -s tests -p test_cli.py --durations 0
python -B -m unittest discover -s tests -p test_build_release.py --durations 0
```

需要完整回归时，一次发现并运行三层。发布前执行完整回归和打包。

```bash
python -B -m unittest discover -s tests --durations 0
python -B tools/build_release.py
```

使用 Python 3.10 或 3.11 时省略 `--durations 0`。打包命令将三个 ZIP 和 `SHA256SUMS` 输出到 `dist/`。验收覆盖命名依赖、单元回送、停止条件、不可逆闸门和安装包的路径及字节一致性。

## 拆分器简报

- 项目布局均为 `.agents/skills/` 的宿主共用打包单元。每个宿主仍分别记录归档检查、原生加载和实际任务调用。首次验收中 Antigravity 的方案探针有实际回复，DeepSeek Harness 的加载器可读取同一入口，模型请求在凭据检查处停止。
- 放行节点读取 `decisions`，重试节点读取 `retry`。轨迹解析成功时退出码同为 0，两种队列可不同。解包执行的正反用例覆盖了这一点。
- 图的遍历保留计划中声明的依赖顺序。变更此代码节点时保留跨哈希种子的回送顺序测试。[CLI 回归用例](tests/test_cli.py)
