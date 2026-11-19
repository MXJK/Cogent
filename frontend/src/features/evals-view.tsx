import { memo } from 'react';
import { ViewPanel } from '../components/ViewPanel';

export const EvaluationsView = memo(function EvaluationsView() {
 return (<ViewPanel id="evals-view" aria-labelledby="evals-title" view="evals" className="view-panel">
          <header className="view-header compact">
            <div >

              <h1 id="evals-title">{"评测"}</h1>
              <p >{"任务验收与行为回归分开报告。先检查覆盖率和执行错误，再比较质量与消耗。"}</p>
            </div>
            <div className="eval-launcher">
              <label className="eval-provider-field" htmlFor="eval-suite-select">启动套件<select id="eval-suite-select"><option value="cogent_trajectory_v4">行为回归 · 8 题</option><option value="cogent_tasks_v1">任务验收 · dev</option></select></label>
              <label className="eval-provider-field" htmlFor="eval-repetitions">每题重复<input id="eval-repetitions" type="number" min="1" max="10" defaultValue="3" /></label>
              <label className="eval-provider-field" htmlFor="eval-provider-select">{"Provider\n                "}<select id="eval-provider-select">
                  <option value="fake">{"fake（离线，零成本）"}</option>
                </select>
              </label>
              <button id="run-eval-btn" className="button primary" type="button">{"运行评测"}</button>
              <button id="cancel-eval-btn" className="button secondary" type="button" hidden>{"取消评测"}</button>
              <button id="refresh-eval-btn" className="button secondary" type="button">{"刷新"}</button>
            </div>
          </header>

          <div id="eval-progress" className="eval-progress" hidden={true}>
            <div className="eval-progress-bar"><span id="eval-progress-fill"></span></div>
            <p id="eval-progress-label">{"正在运行…"}</p>
          </div>

          <article className="surface" aria-label="实验结果">
            <div id="eval-quality-summary" aria-live="polite"><p>选择套件后运行评测；默认每题重复 3 次。</p></div>
          </article>
          <article className="surface" aria-label="配对比较">
            <div className="eval-launcher">
              <label className="eval-provider-field" htmlFor="eval-reference">比较参照<select id="eval-reference"><option value="">当前基线</option></select></label>
              <label className="eval-provider-field" htmlFor="eval-variable">允许变化的变量<select id="eval-variable">
                <option value="none">无 · 重复对照</option><option value="model">模型（系统固定）</option>
                <option value="environment.source_hash">系统源码（模型固定）</option>
                <option value="environment.llm_max_output_tokens">最大输出 Token</option>
                <option value="environment.llm_max_retries">Provider 重试上限</option>
                <option value="environment.llm_timeout_seconds">Provider 超时</option>
                <option value="environment.llm_context_input_token_ratio">上下文输入比例</option>
              </select></label>
              <button id="compare-eval-btn" className="button secondary" type="button">配对比较</button>
            </div>
            <div id="eval-comparison-result" aria-live="polite"><p>选择历史运行以比较相同任务。</p></div>
          </article>
          <article className="surface eval-alert-surface">
            <div className="surface-heading">
              <div ><h2 >{"预警"}</h2><p >{"正确性与显式预算规则对各模型一致；步数、Token 和耗时仅作诊断。"}</p></div>
              <span id="eval-alert-count" className="meta-badge">{"0"}</span>
            </div>
            <details><summary>展开规则预警</summary><div id="eval-alert-list" className="eval-alert-list"><div className="empty-state">{"尚未运行评测"}</div></div></details>
          </article>

          <details><summary>过程与消耗诊断</summary><div id="eval-metric-grid" className="metrics-grid eval-metric-grid">
            <div className="empty-state">{"尚未运行评测"}</div>
          </div></details>

          <article className="surface">
            <div className="surface-heading">
              <div ><h2 >{"用例结果"}</h2><p >{"展开每次试验，查看任务、答案、文件变化和验收证据。"}</p></div>
              <span id="eval-case-summary" className="meta-badge">{"0/0"}</span>
            </div>
            <div id="eval-case-list" className="eval-case-list"><div className="empty-state">{"尚未运行评测"}</div></div>
          </article>

          <article className="surface">
            <div className="surface-heading">
              <div ><h2 >{"历史"}</h2><p >{"点击任意一次查看详情；可把某次结果固化为该 Provider 的基线。"}</p></div>
              <button id="pin-eval-baseline-btn" className="text-button" type="button" disabled={true}>{"设为基线"}</button>
            </div>
            <div id="eval-history-list" className="eval-history-list"><div className="empty-state">{"暂无历史"}</div></div>
          </article>
        </ViewPanel>);
});
