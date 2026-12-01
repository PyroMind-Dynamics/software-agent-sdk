# EchoMind MME-Industry 视觉 SFT 交接

## 项目背景

EchoMind 负责和用户确认实验方案、登记数据产物、安排后续任务。Pyromind 平台负责实际运行训练和评测。Harness 是 EchoMind 承载模型调用、文件读写和终端工具的执行环境。当前开发环境的 Kafka 尚未接通，Pyromind 上已提交的任务可以独立运行，但完成消息可能需要人工核对后再让 Agent 继续。会话内的方案、产物登记和人工审批由 EchoMind 自己处理。

本轮目标是在 `/workspace/datasets/mme-industry/` 上做小规模视觉 LoRA SFT。数据共 1,050 道工业图片选择题。按原图分组并兼顾行业分布，将数据按约 70%／15%／15% 划为训练、验证、测试集。用验证集选模型，让基座和微调模型在同一份留出测试集上比较选项正确率与裸字母输出率。前一轮曾用 InspectVQA 训练、用 MME-Industry 做外部评测，那次结果无法回答这轮留出测试上的训练效果。

## 当前进展

2026-11-30 23:44 核对的最新会话是 `dd28134c6deb4bf4a19590cfefee64a3`。计划已审阅并启动项目，会话仍在运行，入口任务 `split_mme_industry` 在后端显示为 `queued`。当时未见基座评测或 SFT 的平台任务 ID。接手时先读取最新快照，核对平台提交记录和实际文件后再决定是否续跑。

前一会话 `61c559028e054be3a6c3ecf941fc494a` 已暂停。它曾完成 735／157／158 题的划分和校验，但登记未完成。用户后来确认清理了当时的划分文件、脚本和共享计划，MME-Industry 原始数据保留。最新会话已再次创建共享计划，应按会话区分前后两次执行。

## 已确认的问题和修改

| 问题 | 证据与当前状态 |
|---|---|
| 项目计划写到了共享目录 | 会话应读写自己的 `public_data/workflowPLAN.json`，两个 MME 会话都写到了账号共用的 `/workspace/public_data/workflowPLAN.json`。最新会话先检查该文件，发现不存在后又用终端创建了它。前一会话因此出现数据划分已完成、后端仍显示 `queued` 的情况。已记录，代码尚未修复。[路径与复现记录](../.pr/workspace-path-unification-plan.md#2026-11-30--工作流计划误写共享目录) |
| 准备阶段读取执行技能被拒绝 | Agent 沿通用 SDK 指南读取项目启动后才开放的评测技能。已更新操作指南、准备技能以及普通和 DeepSeek 两套准备指令，保留阶段权限。30 项相关测试通过，尚未用真实模型验证是否还会尝试误读。[问题与轨迹](echomind-preparation.md#2026-11-30--准备阶段误读执行技能) |
| 后端已发出审批，页面仍显示执行中 | 这次已确认后端有待审批记录、页面未及时显示。前端有实时事件流，但连接无消息时可能继续显示旧状态。曾加入定时补查，按用户要求已撤回。仍需定位丢事件、断线或快照刷新失败发生在哪一环。 |
| 点击旧审批返回 409 | 开发后端重载后，等待审批的执行已中断，快照仍保留审批。已修复读取暂停会话时清理这种失效审批，在真实会话确认待审批归零，原命令未执行。72 项相关测试通过。此修改处理的是失效审批，页面延迟仍单独排查。[恢复逻辑](../pyromind-runtime/pyromind_runtime/application/conversation_runtime.py) |
| 报告文件能读取，登记却找不到文件 | 前一会话两次按路径保存划分报告快照都返回文件不存在。改用报告内容保存后得到版本 `v31`，阶段仍未完成登记。需要核对快照下载对 `/workspace` 前缀的转换，以及报告保存后是否关联到当前阶段。尚未修复。[快照读取逻辑](../harness-adapter/harness_adapter/artifact_snapshots.py) |
| 准备阶段 Harness 执行偏长 | 最新会话一轮准备执行中，54 次模型调用累计约 13 分钟，54 次工具调用累计约 2 分 14 秒。Agent 多次翻查旧实验和训练器实现，还遇到一次 120 秒模型超时。耗时集中在模型调用和重复探查，尚未优化。[Langfuse 轨迹](https://lanfuse-cn-aliyun.pyromind-asia.cn/project/cmw0ftaxy00fie734q269wngc/traces/627dde3fb6b8b23c72836c1fa22c6512) |
| Langfuse 配置接入 | 实际启动链是 `start_actor_dev.sh` → `start_inference.sh` → EchoMind 后端。配置已放在实际使用的 [start_inference.sh](../start_inference.sh)，从现有客户端配置文件读取。已在 Langfuse 验证模型调用和工具失败可查。 |

## 接手时从哪里看

- 后端仓库是 `/Users/xiaoyao/workspace/echomind/software-agent-sdk`，前端仓库是 `/Users/xiaoyao/workspace/echomind/minimal-chat-frontend`。两边都有未提交改动，先查看差异，保留已有工作。
- 后端本地证据位于 `workspace/conversations/<conversation_id>/`。优先用 `product/snapshot.json` 看当前状态，`product/events.jsonl` 对齐工具、审批和任务事件，再用 `pi/session.jsonl` 查工具返回与产物路径。较长的执行用 Langfuse 补充模型和工具耗时。分享日志时摘取必要字段，避免带出会话中的凭据。
- 复核审批延迟时分别记后端创建审批、页面收到更新、用户回应三段时间。历史后端日志能证明请求已产生和何时处理，无法证明页面当时何时显示。复核平台训练时以真实平台任务 ID 为准。
