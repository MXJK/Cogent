import { t } from '../lib/locale';
import { memo } from 'react';
import { ViewPanel } from '../components/ViewPanel';

export const ChatView = memo(function ChatView() {
 return (<ViewPanel id="chat-view" aria-labelledby="chat-title" view="chat" className="view-panel chat-workbench">
          <header id="chat-welcome-header" className="view-header chat-welcome-header">
            <div >

              <h1 id="chat-title">{t("新建任务")}</h1>
              <p >{t("选择工作区，描述你要完成的任务。")}</p>
            </div>
          </header>

          <header id="active-session-header" className="active-session-header" hidden={true}>
            <div className="active-session-heading">
              <span className="active-session-mark" aria-hidden="true"><i ></i></span>
              <div >
                <p >{"Active conversation"}</p>
                <h1 id="active-session-title">{t("当前会话")}</h1>
              </div>
            </div>
            <div className="active-session-actions">
              <span id="chat-meta" className="status-pill neutral" role="status" aria-live="polite">
                <span className="status-dot" aria-hidden="true"></span><span >{t("等待输入")}</span>
              </span>

            </div>
          </header>

          <div id="chat-output" className="conversation" aria-label={t("对话内容")} tabIndex={0}>
            <div className="welcome-state">
              <div className="welcome-content"><h2>{t("从一个具体问题开始")}</h2><p>{t("查看项目、修改代码或排查问题。需要确认时，Agent 会在这里等待。")}</p>
                <div className="prompt-grid" aria-label={t("推荐问题")}>
                  <button type="button" className="prompt-card" data-prompt={t("解释这个项目的核心架构和请求调用链")}>
                    <span >{t("理解项目")}</span><strong >{t("解释核心架构和请求调用链")}</strong>
                  </button>
                  <button type="button" className="prompt-card" data-prompt={t("帮我分析 SSE 流式输出的实现与异常处理")}>
                    <span >{t("分析实现")}</span><strong >{t("检查 SSE 流式输出")}</strong>
                  </button>
                  <button type="button" className="prompt-card" data-prompt={t("为这个项目设计一套可靠的测试策略")}>
                    <span >{t("规划质量")}</span><strong >{t("设计可靠的测试策略")}</strong>
                  </button>
                </div>
              </div>
            </div>
          </div>

          <div className="composer-wrap">
            <button id="jump-to-latest-btn" className="jump-to-latest button secondary" type="button" hidden={true}>{t("回到底部")}<svg className="app-icon" aria-hidden="true"><use href="#icon-arrow-down"></use></svg>
            </button>
            <div id="archived-session-notice" className="archived-session-notice" hidden={true}>
              <span >{t("这是已归档会话，只能查看历史消息。")}</span>
              <button id="restore-current-session-btn" className="text-button" type="button">{t("恢复并继续")}</button>
            </div>
            <div id="composer-scope-strip" className="composer-scope-strip" aria-label={t("当前执行上下文")}>

              <button id="composer-model-btn" className="scope-chip model-scope" type="button">
                <svg className="app-icon" aria-hidden="true"><use href="#icon-model"></use></svg>
                <span className="scope-chip-copy"><small >{"Model"}</small><strong id="composer-model-label">{t("默认配置")}</strong></span>
                <em >{t("配置")}</em>
              </button>
              <button id="composer-context-budget" className="scope-chip context-scope" type="button" aria-live="polite" aria-expanded="false" aria-controls="composer-context-ring-tooltip">
                <svg className="app-icon" aria-hidden="true"><use href="#icon-shield"></use></svg>
                <span className="scope-chip-copy">
                  <small id="composer-context-kicker">{t("本会话累计 Token")}</small>
                  <strong id="composer-context-label">
                    <span id="composer-context-label-full" className="composer-context-label-full">{t("等待首轮请求")}</span>
                    <span id="composer-context-label-compact" className="composer-context-label-compact">{t("等待首轮请求")}</span>
                  </strong>
                </span>
                <span id="composer-context-percentage" className="context-percentage" aria-hidden="true">{"–"}</span>
                <span id="composer-context-ring" className="context-ring" aria-hidden="true">
                  <svg className="context-ring-svg" viewBox="0 0 36 36">
                    <circle className="context-ring-track" cx="18" cy="18" r="15.5"></circle>
                    <circle id="composer-context-ring-fill" className="context-ring-fill" cx="18" cy="18" r="15.5"></circle>
                  </svg>
                  <strong id="composer-context-ring-label">{"–"}</strong>
                </span>
              </button>
            </div>
            <div className="composer">
              <div id="slash-command-menu" className="slash-command-menu" role="listbox" aria-label={t("可用命令")} hidden={true}>
                <div className="slash-command-heading">
                  <strong id="slash-command-title">{t("命令与能力")}</strong>
                  <span >{t("↑↓ 选择 · Enter 使用 · Esc 关闭")}</span>
                </div>
                <div id="slash-command-options" className="slash-command-options"></div>
                <p id="slash-command-status" className="slash-command-status" role="status" aria-live="polite"></p>
              </div>
              <label className="sr-only" htmlFor="chat-message-input">{t("输入消息")}</label>
              <textarea id="chat-message-input" rows={2} maxLength={8000} placeholder={t("输入消息，键入 / 使用 Skill 或 MCP，Enter 发送…")} aria-autocomplete="list" aria-controls="slash-command-menu" aria-expanded="false"></textarea>
              <div className="composer-mode-bar">
                <div className="composer-tools">                      <label id="approval-mode-control" className="composer-mode-control approval-mode-control" htmlFor="permission-mode-input">
                        <span >{t("权限模式")}</span>
                        <select id="permission-mode-input" aria-label={t("Cogent 权限模式")}>
                          <option value="default">{t("逐次确认")}</option>
                          <option value="acceptEdits">{t("接受文件编辑")}</option>
                          <option value="plan">{t("只读规划")}</option>
                          <option value="bypassPermissions">{t("跳过普通确认")}</option>
                        </select>
                        <em id="permission-mode-hint" className="approval-mode-hint">{t("只读自动执行；写入和命令逐次确认")}</em>
                      </label>
                  <details id="composer-config" className="composer-config">
                    <summary >
                      <svg className="app-icon" aria-hidden="true"><use href="#icon-sliders"></use></svg>{t("运行配置")}</summary>
                    <div className="composer-config-panel">
                      <div className="model-config-heading"><strong>{t("模型配置")}</strong><span>{t("当前会话")}</span></div>
                      <label className="composer-mode-control model-auto-control" htmlFor="auto-model-toggle">
                        <input id="auto-model-toggle" type="checkbox" defaultChecked={true} />
                        <span >{t("Agent 自动选模")}</span>
                      </label>
                      <div className="composer-mode-control model-choice-control">
                    <label id="session-model-label" htmlFor="session-model-select">{t("路由策略")}</label>
                    <select id="session-model-select" aria-label={t("会话模型或自动路由策略")}>
                      <option value="smart">{t("智能 · 按任务难度")}</option>
                      <option value="quality">{t("质量优先")}</option>
                      <option value="cost">{t("成本优先")}</option>
                      <option value="latency">{t("速度优先")}</option>
                    </select>
                    <button id="model-picker-trigger" className="model-picker-trigger" type="button" aria-labelledby="session-model-label model-picker-trigger-content" aria-haspopup="listbox" aria-controls="model-picker-menu" aria-expanded="false" hidden={true}>
                      <span id="model-picker-trigger-content" className="model-picker-trigger-content">{t("选择首选模型")}</span>
                      <span className="model-picker-chevron" aria-hidden="true"></span>
                    </button>
                    <div id="model-picker-menu" className="model-picker-menu" role="listbox" aria-label={t("首选模型")} hidden={true}>
                      <div className="model-picker-legend" aria-label={t("延迟颜色说明")}>
                        <span ><i className="latency-dot fast"></i>{"≤ 1000 ms"}</span>
                        <span ><i className="latency-dot moderate"></i>{"1000–3000 ms"}</span>
                        <span ><i className="latency-dot slow"></i>{"> 3000 ms"}</span>
                      </div>
                      <div id="model-picker-options" className="model-picker-options"></div>
                    </div>
                      </div>
                      <label id="model-fallback-control" className="composer-mode-control model-auto-control" htmlFor="model-fallback-toggle" hidden={true}>
                        <input id="model-fallback-toggle" type="checkbox" defaultChecked={true} />
                        <span >{t("不可用时自动切换")}</span>
                      </label>

                    </div>
                  </details>
                </div>
                <span id="composer-mode-description">{t("Cogent 统一处理对话和代码任务；权限边界始终生效。")}</span>
              </div>
              <div className="composer-footer">
                <div className="composer-hints">
                  <span id="composer-context">{t("默认模型")}</span>
                  <span >{t("/ 调用命令与能力")}</span>
                  <span >{t("内容上限 8,000 字符")}</span>
                </div>
                <div className="button-row">
                  <button id="stop-chat-btn" className="button ghost hidden" type="button">
                    <svg className="app-icon" aria-hidden="true"><use href="#icon-stop"></use></svg>{t("取消运行")}</button>
                  <button id="agent-run-control-btn" className="icon-button composer-run-control" type="button" aria-label={t("暂停 Agent")} title={t("暂停 Agent")} hidden={true}>
                    <svg className="app-icon" aria-hidden="true"><use href="#icon-pause"></use></svg>
                  </button>
                  <button id="send-chat-btn" className="button primary" type="button">{t("发送")}<svg className="app-icon" aria-hidden="true"><use href="#icon-arrow-up"></use></svg>
                  </button>
                </div>
              </div>
            </div>
          </div>
        </ViewPanel>);
});
