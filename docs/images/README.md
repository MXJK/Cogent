# README 页面截图

[中文首页](../../README.md) · [English README](../../README.en.md)

2026-11-06 从当前已构建的 Cogent 前端采集，使用 Ego 浏览器与隔离的本地 FastAPI 服务。
图片是实际页面截图，未使用设计稿、生成式图片或替换页面业务内容。

| 文件 | 内容 |
| --- | --- |
| `workbench-dark.png` | 深色对话、完成态 Run 与 Trace |
| `workbench-light.png` | 同一会话的浅色主题 |
| `models.png` | Provider 管理；未配置真实凭据，保留实际不可用状态 |
| `knowledge-base.png` | 演示知识库与两份真实索引的仓库说明文档 |

## 数据与验证边界

服务使用 `llm_provider=fake`、`embedding_provider=local`、内存 Secret Store，
工作区与文件存储位于临时目录。Run、模型目录和知识库使用测试用内存后端；截图不验证重启持久性。
没有使用真实 API Key、私人项目内容或付费模型请求。

对话中的 `fake model reply` 是测试 Provider 的实际回复，显示的用量、延迟和模型状态属于
演示数据。知识库通过页面上传 `frontend/README.md` 与 `docs/hooks.md`，等待索引完成后采集；
本地 embedding 的索引结果不代表生产 BGE-M3/Qdrant 的检索质量。
截图前仅隐藏浏览器翻译扩展的悬浮按钮，未改变 Cogent 内容或样式。

## 更新方法

1. 构建需要展示的前端版本，使用临时工作区和独立存储启动本地服务。
2. 使用 fake provider 与本地 embedding，不加载真实凭据或用户数据。
3. 登记临时工作区，发送演示任务，等待完成，打开右侧 Trace。
4. 分别采集深色与浅色主题，再采集模型管理与已建立索引的知识库。
5. 统一使用 1200 × 677 CSS 像素视口、1 倍像素比，保存为本目录同名 PNG；保留实际状态。
6. 检查图片中没有扩展浮层、密钥或私人路径，并同步两份 README 和采集日期。

在 Ego 中可通过 `page.cdp('Emulation.setDeviceMetricsOverride', ...)` 设置视口，再使用
`Page.captureScreenshot` 获取 PNG；原生窗口截图可能受浏览器窗口尺寸限制。
