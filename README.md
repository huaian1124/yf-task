# yf-task

把一个任务拆成有输入、产物和检查的单元，用工作图组织依赖和并行，在单元内循环修正。每次只重跑失败单元。需要公开发布、写入正式数据等难以逆转的动作时，由用户批准。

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

每个任务需要定义自己的检查。随包的 `scripts/check_run.py` 可用 Python 3.10 或更新版本审计 JSON 运行记录。真正的并行隔离、命令运行和写入权限由宿主提供。[工作流](yf-task/references/workflow.md)含记录示例和状态说明。批量轨迹可用 --stream --delta 逐批读变化。需要跨调用续跑时使用 --state。证据指定 SHA-256 后可用 --verify-evidence 核对文件。

## 本地验收和打包

```bash
python -B -m unittest discover -v -s tests
python -B tools/build_release.py
```

第二条命令将三个 ZIP 输出到 `dist/` 并生成 SHA256SUMS。验收覆盖命名依赖、单元回送、停止条件、不可逆闸门和安装包的路径及字节一致性。

## 拆分器简报

- 项目布局均为 `.agents/skills/` 的宿主共用打包单元。每个宿主仍分别记录归档检查、原生加载和实际任务调用。首次验收中 Antigravity 的方案探针有实际回复，DeepSeek Harness 的加载器可读取同一入口，模型请求在凭据检查处停止。
- 放行节点读取 `decisions`，重试节点读取 `retry`。轨迹解析成功时退出码同为 0，两种队列可不同。解包执行的正反用例覆盖了这一点。
- 图的遍历保留计划中声明的依赖顺序。变更此代码节点时保留跨哈希种子的回送顺序测试。[验收用例](tests/test_check_run.py)

单次审计只需要把结果概况交给模型时，可加 `--summary-report 新报告.json`。标准输出含各状态计数、反馈条数、完整报告路径与 SHA-256。完整报告保留每条决策和反馈，退出码与默认单次审计一致。输出路径须是尚不存在的文件，父目录须已存在。
