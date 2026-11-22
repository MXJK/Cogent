# 对话模型选择器 UI 验证

实施于 2026-11-09，最终浏览器复核于 2026-11-10。

## 范围与设计审查

React 19 / Vite SPA，自定义 CSS，无 Tailwind 或外部组件库；复用已有深浅主题 token。

| 层面 | 级别 | 原问题（实际渲染） | 规则 | 修复 |
| --- | --- | --- | --- | --- |
| 布局 | P0 | 375px 下弹层从偏右按钮展开，模型列表超出视口 | §3.3.1 | 相对 composer 定位、限制宽高，内部列表滚动 |
| 层级 | P1 | 标签折行，名称与指标竞争注意力 | §2.1 / §3.6 | 标签独立成行，名称 600 字重、指标 400 字重 |
| 风格与深度 | P1 | 发光圆点、过粗字重和嵌套浮窗与紧凑工作台不一致 | §1.5 / §6.2.1 | 复用语义色、5px 控件/8px 面板圆角、单层阴影，内嵌模型列表 |

仅修改 ChatView 展示结构和 compact.css；运行时选模逻辑、排序、延迟数据、偏好 API、
路由和 fallback 规则不变。文案将“不可用时 fallback”改为“不可用时自动切换”。
未增加依赖、迁移、部署或提交。

## 自动化

| 命令 | 结果 |
| --- | --- |
| `npm --prefix frontend run build` | TypeScript / Vite 通过，静态资源已重建；保留既有主 JS chunk 超过 500 kB 提示 |
| `npm --prefix frontend test` | 20 passed / 5 files |
| `node --test tests/test_model_config_dismiss.mjs` | 6 passed |
| `.venv/bin/python -m pytest -q` | 882 passed、12 skipped、1 failed；108 subtests passed |
| `.venv/bin/python -m compileall ai_agent_platform tests evals` | Passed |
| `.venv/bin/python INTERVIEW_NOTES/validate.py` | 24 Markdown / 46 capabilities 通过；保留既有证据基线漂移提醒 |
| `git diff --check` | Passed |

Python 唯一失败仍为 `tests/test_cogent_tool_results.py::test_result_storage_never_follows_symlinked_parent`：
测试期望 `OSError`，managed-file reader 抛出 `ValueError`。
[前次改版验收](frontend-redesign-2026-11-06.md)已记录同一失败，本次没有修改相关后端代码。

## 浏览器验证

使用 Ego 和本地 Vite。初始问题从本地页面观察；最终模型选项由浏览器内存 fixture 提供，
包含普通名称、长名称/长 ID、禁用项与延迟数值。偏好写请求被浏览器内存响应拦截，
其他后端写请求被阻断；不修改真实会话，不调用付费模型，不验证偏好后端持久性。
截图侧栏为本地已有会话摘要；粉色悬浮按钮为浏览器扩展，不属于产品。

[布局检查](model-picker-2026-11-09/layout-checks.json)：1280×800 和 375×812 各覆盖深浅主题，
四组均无横向溢出、面板完整位于视口内，fallback 控件未裁切。

[交互检查](model-picker-2026-11-09/interaction-checks.json)：键盘选模、Escape 分层关闭及焦点返回、
自动选模与路由策略切换、外部点击关闭、无可用模型时的禁用提示。

- [深色桌面](model-picker-2026-11-09/desktop-dark.png)
- [浅色桌面](model-picker-2026-11-09/desktop-light.png)
- [深色移动端](model-picker-2026-11-09/mobile-dark.png)
- [浅色移动端](model-picker-2026-11-09/mobile-light.png)

最终复核已修复桌面底部控件裁切，使用最新 CSS 重新采集截图。
