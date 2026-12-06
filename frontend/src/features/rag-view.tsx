import { t } from '../lib/locale';
import { memo } from 'react';
import { ReactSlot } from '../components/ReactSlot';
import { ViewPanel } from '../components/ViewPanel';

export const KnowledgeView = memo(function KnowledgeView() {
 return (<ViewPanel id="rag-view" aria-labelledby="rag-title" view="rag" className="view-panel">
          <header className="view-header compact">
            <div >

              <h1 id="rag-title">{t("知识库")}</h1>
              <p >{t("选中一个知识库，集中管理文档、索引健康和检索问答。")}</p>
            </div>
            <span id="rag-status" className="meta-badge" role="status" aria-live="polite">{t("等待加载")}</span>
          </header>

          <div className="knowledge-workbench">
            <aside className="surface knowledge-catalog" aria-label={t("知识库目录")}>
              <div className="knowledge-catalog-heading">
                <div ><span className="utility-label">{"Knowledge bases"}</span><h2 >{t("知识库")}</h2></div>
                <button id="new-knowledge-base-btn" className="icon-button compact-icon" type="button" aria-label={t("新建知识库")} title={t("新建知识库")}>
                  <svg className="app-icon" aria-hidden="true"><use href="#icon-plus"></use></svg>
                </button>
              </div>
              <label className="mobile-kb-selector" htmlFor="mobile-knowledge-base-select">
                <span >{t("当前知识库")}</span>
                <select id="mobile-knowledge-base-select" aria-label={t("选择当前知识库")}></select>
              </label>
              <label className="catalog-search" htmlFor="knowledge-base-search-input">
                <span className="sr-only">{t("搜索知识库")}</span>
                <input id="knowledge-base-search-input" type="search" placeholder={t("搜索名称、ID 或标签")} />
              </label>
              <div id="knowledge-base-list" className="knowledge-base-list" role="listbox" aria-label={t("选择知识库")}><ReactSlot name="knowledge-bases" /></div>
              <button id="refresh-knowledge-bases-btn" className="text-button catalog-refresh" type="button">{t("刷新目录")}</button>
            </aside>

            <section className="knowledge-detail" aria-label={t("当前知识库")}>
              <header className="surface knowledge-context-header">
                <input id="kb-id-input" type="hidden" />
                <div className="knowledge-context-copy">
                  <span className="utility-label">{t("当前知识库")}</span>
                  <h2 id="selected-kb-name">{t("请选择知识库")}</h2>
                  <p id="selected-kb-description">{t("选中后即可查看和管理文档。")}</p>
                  <div id="selected-kb-tags" className="tag-row"></div>
                </div>
                <div className="knowledge-health-summary" aria-live="polite">
                  <span id="selected-kb-health" className="index-status neutral"><i aria-hidden="true"></i>{t("未选择")}</span>
                  <strong id="selected-kb-document-count">{"—"}</strong>
                  <small >{t("个文档")}</small>
                </div>
              </header>

              <div className="knowledge-tabs" role="tablist" aria-label={t("知识库功能")}>
                <button id="knowledge-documents-tab" className="knowledge-tab active" type="button" role="tab" aria-selected="true" aria-controls="knowledge-documents-panel" data-rag-tab="documents">{t("文档")}</button>
                <button id="knowledge-ask-tab" className="knowledge-tab" type="button" role="tab" aria-selected="false" aria-controls="knowledge-ask-panel" data-rag-tab="ask">{t("检索问答")}</button>
                <button id="knowledge-settings-tab" className="knowledge-tab" type="button" role="tab" aria-selected="false" aria-controls="knowledge-settings-panel" data-rag-tab="settings">{t("设置")}</button>
              </div>

              <section id="knowledge-documents-panel" className="surface knowledge-tab-panel" role="tabpanel" aria-labelledby="knowledge-documents-tab" data-rag-tab-panel="documents">
                <div className="document-toolbar">
                  <div className="document-filters">
                    <label htmlFor="document-search-input"><span className="sr-only">{t("搜索文档")}</span><input id="document-search-input" type="search" placeholder={t("搜索标题或文件名")} /></label>
                    <label htmlFor="document-status-filter"><span className="sr-only">{t("索引状态")}</span><select id="document-status-filter"><option value="">{t("全部状态")}</option><option value="active">{t("可用")}</option><option value="failed">{t("失败")}</option><option value="embedding">{t("嵌入中")}</option><option value="vector_written">{t("写入中")}</option></select></label>
                    <label htmlFor="document-sort-input"><span className="sr-only">{t("文档排序")}</span><select id="document-sort-input"><option value="updated_at_desc">{t("最近更新")}</option><option value="created_at_desc">{t("最近创建")}</option><option value="title_asc">{t("标题 A–Z")}</option></select></label>
                  </div>
                  <div className="button-row document-actions" aria-label={t("文档批量操作")}>
                    <button id="bulk-delete-documents-btn" className="button ghost" type="button" disabled={true}>{t("删除已选")}</button>
                    <label className="button primary upload-trigger" htmlFor="document-files-input">{t("批量上传")}</label>
                    <input id="document-files-input" className="sr-only" type="file" multiple={true} accept=".pdf,.docx,.md,.markdown,.txt,.html,.json,.yaml,.yml,.toml,.py,.js,.jsx,.ts,.tsx,.css,.go,.java,.rs" />
                  </div>
                </div>
                <div id="selected-document-files" className="upload-queue" hidden={true}></div>
                <div id="document-upload-actions" className="upload-actions" hidden={true}>
                  <span >{t("单个文件最大 20 MiB；同名文件需要显式确认替换。")}</span>
                  <button id="ingest-doc-btn" className="button secondary" type="button">{t("开始上传")}</button>
                </div>
                <div className="document-table-wrap">
                  <table className="document-table">
                    <thead ><tr ><th ><input id="select-all-documents" type="checkbox" aria-label={t("选择当前页所有文档")} /></th><th >{t("文档")}</th><th >{t("索引状态")}</th><th >{t("类型 / 大小")}</th><th >{t("分块")}</th><th >{t("更新时间")}</th></tr></thead>
                    <tbody id="knowledge-document-rows"><ReactSlot name="documents" /></tbody>
                  </table>
                </div>
                <footer className="document-pagination">
                  <span id="document-page-summary">{"—"}</span>
                  <div className="button-row"><button id="previous-document-page" className="button ghost" type="button">{t("上一页")}</button><button id="next-document-page" className="button ghost" type="button">{t("下一页")}</button></div>
                </footer>
              </section>

              <section id="knowledge-ask-panel" className="surface knowledge-tab-panel" role="tabpanel" aria-labelledby="knowledge-ask-tab" data-rag-tab-panel="ask" hidden={true}>
                <div className="surface-heading"><div ><span className="utility-label">{"Retrieval"}</span><h2 >{t("检索并生成回答")}</h2></div></div>
              <label htmlFor="rag-question-input">{t("问题或搜索词")}</label>
              <textarea id="rag-question-input" rows={6} maxLength={4000} defaultValue={t("这个项目主要包含哪些后端能力？")} />
              <details className="advanced-options">
                <summary >
                  <span >{t("检索参数")}</span>
                  <span id="rag-strategy-summary" className="strategy-pill" data-strategy="rrf">{t("策略：检测中")}</span>
                </summary>
                <div className="field-grid">
                  <label htmlFor="rag-limit-input">{t("最终结果数")}<input id="rag-limit-input" type="number" min="1" max="20" defaultValue="5" /></label>
                  <label htmlFor="rag-recall-limit-input">{t("召回候选数")}<input id="rag-recall-limit-input" type="number" min="1" max="100" defaultValue="20" /></label>
                </div>
                <div className="rerank-control">
                  <div >
                    <strong >{t("CrossEncoder 精排")}</strong>
                    <span id="rag-rerank-description">{t("正在检查服务端精排能力…")}</span>
                  </div>
                  <button id="rag-rerank-toggle" className="button rerank-toggle" type="button" aria-pressed="false" disabled={true}>{t("精排：关闭")}</button>
                </div>
              </details>
              <div className="button-row rag-actions">
                <button id="search-rag-btn" className="button secondary" type="button">{t("仅检索")}</button>
                <button id="ask-rag-btn" className="button primary" type="button">{t("生成回答")}</button>
              </div>
              <div id="rag-answer" className="rich-output empty-output">{t("检索结果和回答会显示在这里。")}</div>
              <div id="rag-citations" className="citation-list"></div>
              </section>

              <section id="knowledge-settings-panel" className="surface knowledge-tab-panel" role="tabpanel" aria-labelledby="knowledge-settings-tab" data-rag-tab-panel="settings" hidden={true}>
                <div className="surface-heading"><div ><span className="utility-label">{"Catalog metadata"}</span><h2 id="knowledge-settings-title">{t("知识库设置")}</h2></div></div>
                <div className="field-grid">
                  <label htmlFor="kb-catalog-id-input">{t("知识库 ID")}<input id="kb-catalog-id-input" maxLength={128} placeholder={t("例如 product_docs")} /></label>
                  <label htmlFor="kb-name-input">{t("名称")}<input id="kb-name-input" maxLength={128} placeholder={t("例如 产品文档")} /></label>
                </div>
                <label htmlFor="kb-description-input">{t("描述")}</label>
                <textarea id="kb-description-input" rows={4} maxLength={1000} placeholder={t("说明这个知识库适合回答哪些问题")}></textarea>
                <label htmlFor="kb-tags-input">{t("标签")}</label>
                <input id="kb-tags-input" maxLength={1000} placeholder={t("逗号分隔，例如 产品, API, 使用指南")} />
                <div className="settings-note">{t("Agent 使用名称、描述和标签判断是否需要检索，分类阶段不读取文档正文。")}</div>
                <div className="surface-actions">
                  <button id="delete-knowledge-base-btn" className="button danger" type="button">{t("删除知识库")}</button>
                  <div className="button-row">
                    <button id="create-knowledge-base-btn" className="button primary" type="button">{t("创建知识库")}</button>
                    <button id="update-knowledge-base-btn" className="button secondary" type="button">{t("保存修改")}</button>
                  </div>
                </div>
              </section>
            </section>
          </div>

          <div id="document-drawer" className="document-drawer" hidden={true}>
            <button id="document-drawer-backdrop" className="drawer-backdrop" type="button" aria-label={t("关闭文档详情")}></button>
            <aside className="drawer-panel" role="dialog" aria-modal="true" aria-labelledby="document-drawer-title">
              <header className="drawer-header"><div ><span className="utility-label">{"Document detail"}</span><h2 id="document-drawer-title">{t("文档详情")}</h2></div><button id="close-document-drawer" className="icon-button" type="button" aria-label={t("关闭文档详情")}><svg className="app-icon" aria-hidden="true"><use href="#icon-close"></use></svg></button></header>
              <div className="drawer-body">
                <label htmlFor="document-title-input">{t("标题")}<input id="document-title-input" maxLength={255} /></label>
                <label htmlFor="document-description-input">{t("描述")}<textarea id="document-description-input" rows={4} maxLength={2000}></textarea></label>
                <label htmlFor="document-tags-input">{t("标签")}<input id="document-tags-input" maxLength={1000} placeholder={t("逗号分隔")} /></label>
                <dl id="document-metadata-list" className="document-metadata-list"></dl>
                <div id="document-index-error" className="document-index-error" hidden={true}></div>
                <div className="replace-document-block">
                  <label htmlFor="replace-document-file">{t("替换文件")}<input id="replace-document-file" type="file" accept=".pdf,.docx,.md,.markdown,.txt,.html,.json,.yaml,.yml,.toml,.py,.js,.jsx,.ts,.tsx,.css,.go,.java,.rs" /></label>
                  <p >{t("替换会重新解析和建索引；失败时继续使用旧内容。")}</p>
                  <button id="replace-document-btn" className="button secondary" type="button">{t("替换并重建索引")}</button>
                </div>
              </div>
              <footer className="drawer-footer"><button id="delete-document-btn" className="button danger" type="button">{t("删除文档")}</button><button id="save-document-btn" className="button primary" type="button">{t("保存元数据")}</button></footer>
            </aside>
          </div>
        </ViewPanel>);
});
