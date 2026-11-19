# P0 测试失败复查

日期：2026-11-11（Asia/Hong_Kong）。复查范围为
[P0 验证记录](evaluation-p0-2026-11-10.md) 中两项失败，不涉及 P1 评分器修复。

## HTTP Hook：环境限制

沙箱内原样重跑 `test_http_action_sends_json_and_rejects_redirect`，在
`ThreadingHTTPServer(('127.0.0.1', 0), Handler)` 创建监听端口时得到 PermissionError。
此时尚未执行 HTTP Hook，不能据此判定 Hook 请求或重定向处理有缺陷。

在允许本机回环监听的环境原样复跑该测试，结果 **1 passed**。原断言确认：
成功发送 JSON 上下文，302 重定向被拒绝，接收路径只有 `/ok` 和 `/redirect`，
没有访问 `/unexpected`。测试和 HTTP 生产实现均未修改，也未跳过或 mock 网络。
沙箱禁止监听时该测试仍会失败，应在具备本机监听权限的测试环境验证。

## 符号链接：测试预期过时

`ToolResultFiles.persist` 先调用 `ManagedFiles.read` 检查同名结果，再决定是否写入。
读取层通过目录文件描述符和 `O_NOFOLLOW` 拒绝符号链接，将 ELOOP/ENOTDIR 转换成
`ValueError('Managed file path contains a symbolic link')` 并保留原 OSError cause。
原测试仅接受 OSError，因而将已经生效的安全拒绝误判为失败。

修正只位于 `tests/test_cogent_tool_results.py`：

- 精确断言 ValueError 消息，并断言 cause 为 OSError；未使用宽泛 Exception 或多异常兜底。
- 参数化 `.cogent`、session 目录和 tool-results 目录三种父路径层级。
- workspace 与 outside 使用不同目录，明确测试越出工作区的链接目标。
- 验证外部目录没有新增文件、原有文件内容未变、符号链接仍在、结果引用字典未增加。

生产代码及异常契约均未修改。这是对既有安全行为的测试校正，不是 P0 放宽评分规则，
也不是改变 P1 反例旧预期。

## 验证

| 命令 | 结果 |
| --- | --- |
| 沙箱内单独复跑原两项失败 | 两项均复现，与 P0 日志一致 |
| 允许回环监听时单独复跑 HTTP Hook | 1 passed |
| `.venv/bin/python -m pytest -q tests/test_cogent_tool_results.py tests/test_cogent_file_history.py` | 17 passed |
| `.venv/bin/python -m pytest -q`（允许本机回环监听） | 896 passed、12 skipped；108 subtests passed；0 failed |
| `.venv/bin/python -m compileall ai_agent_platform tests evals` | 通过 |
| `.venv/bin/python INTERVIEW_NOTES/validate.py` | 24 Markdown / 48 capabilities 通过；保留相对历史提交的证据变更提示 |
| `git diff --check` | 通过 |

README、手册根、Part 08 与 facts 同步复查结论；旧 P0 日志保留当时的失败事实。
既有用户改动保持原状；没有部署、迁移、提交或真实模型调用。

全量测试脱敏日志：[pytest.log](evaluation-failures-2026-11-11/pytest.log)。
仍有一项依赖弃用警告（anyio BlockingPortal），不影响本次测试结果；12 skipped 不能视为已验证。
