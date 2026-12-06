# 工作台与执行边界

[项目首页](../README.md) · [English README](../README.en.md) · [完整技术参考](reference.zh-CN.md)

本文承接 README 中的交互与运行细节，描述当前实现，不改变服务契约。

## 页面与前端结构

工作台采用 React + TypeScript + Vite，源码位于 `frontend/`，生产构建由 FastAPI 托管。
九个页面的骨架（对话、知识库、记忆、模型、租户与 MaaS、工具、会话记录、审计、运行中心）、导航、租户/模型/Skill/MCP/知识库/会话列表与 Run 详情使用 React；
聊天流、审批、ChangeSet、记忆与审计仍保留按领域拆分的 JavaScript 控制器和部分
DOM 渲染（评测不在前端展示，统一由后端 API 与 CLI 执行）。当前是渐进迁移，并非全量 TypeScript/React 状态管理。

布局包含左侧九个入口（非管理员租户自动隐藏管理视图）和最近 5 个会话、中间任务内容，以及对话右侧的“变更 / Trace / 上下文”。
导航与详情可拖动或用键盘调宽；管理页默认收起详情。小于 1200px 时详情使用覆盖抽屉，
小于 900px 时导航也收进抽屉。消息采用平面文档流，输入区固定在主区底部。
模型与工具页使用 Tab、紧凑列表和保留草稿的编辑弹窗。

外观提供深色、浅色、跟随系统，默认跟随系统。主题在首屏解析，偏好仅保存在浏览器的
`cogent.appearance`；切换不重建会话、Run 或 SSE。带工具调用的模型中间轮次文本会在展示层
重置，最终模型轮次保留为回答正文。

## Run 详情与 Trace

详情面板只投影已有 Run/Event/ChangeSet，不增加轮询。恢复已结束 Run 时读取一次完整事件
历史。右侧 Trace 先折叠连续的回答增量，再显示最近 100 条执行记录；「打开完整审计」定位到当前 Run。

完整审计默认折叠连续的回答增量，展开可读合并文本。回答重置会把此前对应的文本标为
「临时输出已清空」。工具、审批、重试和错误保持独立记录。「原始事件」按序展示持久化
事件，包括每条增量和重置。两种视图均为每页最多 100 条，展开时才格式化 payload。同一 Run
使用 `after` 游标增量刷新，保留当前页和已展开内容。首次打开仍获取完整历史，分页只限制 DOM 渲染量。

## Subagent、Agent Teams 与 worktree

Agent 定义、邮箱、共享任务与 worktree 生命周期参考 mewcode 的设计。
定义按项目 `.cogent/agents/*.md`、用户 `~/.cogent/agents/*.md`、内置定义的顺序加载，
同名项目定义优先。前台子任务使用持久子 Run；后台/团队队友使用进程内执行器与独立 Git
worktree，结果通过任务状态和通知回到 lead Run，不启动或模拟 tmux/iTerm2 窗格。

`Agent`、`TaskGet/List/Stop`、`TeamCreate/Delete`、`SendMessage`、`TaskCreate/Update`
与 `Enter/ExitWorktree` 均经过冻结工具池与既有权限链。当前 Run 的 execution root 不会被
`EnterWorktree` 中途替换；命名 worktree 用于隔离子 Run。

子 Run 保留内部会话标识，模型预算与实际 usage 归属 parent Session，并用 child Run ID
作为 resource 区分。前台子任务失败作为失败的 `Agent` 工具结果返回。
新 worktree 不复制 `.env`，也不链接 `.venv` 或 `node_modules`；干净 worktree 自动清理，
有提交或未提交改动的 worktree 保留并在结果中报告。

## 文件历史与扩展

执行工作区复制、基线和文件历史快照跳过 `.venv-*` 目录。FileHistory 通过 SHA-256
验证内容寻址 blob；读取回滚数据时不受普通受管文件默认 8 MB 上限限制。

生命周期 Hook 默认关闭，由服务端显式配置；条件与动作设计参考 mewcode，执行账本随 Run
保存，恢复时不自动重放结果不确定的外部副作用。见 [Hook 配置](hooks.md)。
推荐 MCP profile 的安装与五项连接边界见[技术参考](reference.zh-CN.md#可选推荐-mcp-profile)。

## 证据与维护

- [前端开发说明](../frontend/README.md)：组件与控制器的 DOM 所有权、构建及测试命令。
- [改版验收记录](verification/frontend-redesign-2026-11-06.md)：自动化结果与浏览器覆盖范围。
- [README 截图说明](images/README.md)：演示环境、截图来源与更新方式。
- 本地面试手册 `INTERVIEW_NOTES.md` 与 `INTERVIEW_NOTES/` 由 Git 忽略，不作为公开文档依赖。
