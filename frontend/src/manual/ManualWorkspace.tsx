import { useEffect, useState } from 'react'
import type { FormEvent } from 'react'
import { capabilities, readRun, submitRun } from './client'
import type { ManualRun } from './client'
import './manual.css'

const labels: Record<string, string> = {
  source: '來源信譽', reputation: '來源信譽', corroboration: '獨立佐證', recency: '時效性', manipulation: '可疑用語',
}

export default function ManualWorkspace() {
  const [ready, setReady] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [result, setResult] = useState<ManualRun | null>(null)
  const [runId, setRunId] = useState('')

  useEffect(() => {
    let active = true
    void capabilities().then(() => { if (active) setReady(true) }).catch((cause: unknown) => {
      if (active) setError(cause instanceof Error ? cause.message : '服務狀態確認失敗。')
    })
    return () => { active = false }
  }, [])

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy || !ready) return
    const form = new FormData(event.currentTarget)
    const value = (name: string) => String(form.get(name) || '').trim()
    const date = new Date(value('timestamp'))
    if (!Number.isFinite(date.getTime()) || date.getTime() > Date.now()) {
      setError('證據時間必須是有效且不晚於現在的時間。')
      return
    }
    const url = value('url')
    if (url && !/^https?:\/\//i.test(url)) { setError('來源網址只接受 http 或 https。'); return }
    const independentSources = value('independent').split('\n').map(item => item.trim()).filter(Boolean)
    if (independentSources.length > 10 || independentSources.some(item => item.length > 200)) {
      setError('獨立佐證最多 10 個來源，每個來源最多 200 字。'); return
    }
    setBusy(true); setError(''); setResult(null)
    try {
      const run = await submitRun({
        coin: value('coin'), query: value('query'), claims: [{
          text: value('claim'), document: {
            kind: value('kind'), source: value('source'), text: value('evidence'),
            timestamp: date.toISOString(), url,
          }, independent_sources: independentSources,
        }],
      })
      setResult(run); setRunId(run.run_id)
    } catch (cause) { setError(cause instanceof Error ? cause.message : '評分失敗；未確認保存。') }
    finally { setBusy(false) }
  }

  async function load() {
    if (busy || !ready) return
    setBusy(true); setError(''); setResult(null)
    try { setResult(await readRun(runId.trim())) }
    catch (cause) { setError(cause instanceof Error ? cause.message : '讀取失敗。') }
    finally { setBusy(false) }
  }

  return <div className="manual-workspace">
    <header className="manual-header">
      <a href="/" className="manual-brand" aria-label="TrustForge 首頁"><span aria-hidden="true">T</span> TRUSTFORGE</a>
      <span className="manual-status"><i aria-hidden="true" /> 手動驗證版本</span>
    </header>
    <main className="manual-main">
      <section className="manual-intro">
        <p className="manual-eyebrow">EVIDENCE → EXPLAINABLE TRUST</p>
        <h1>讓每一份證據，<br /><em>都有可追溯的分數。</em></h1>
        <p>以人工提供的證據，執行 TrustForge 原有信任評分核心。查看來源、時效、佐證與可疑用語如何影響結果。</p>
        <div className="manual-chips"><span>LLM 關閉</span><span>自動工作關閉</span><span>人工提交才執行</span></div>
      </section>
      <aside className="manual-notice">
        <strong>目前可用：人工證據規則評分與成果讀回</strong>
        <p>來源與獨立佐證皆由你提供，未經系統獨立驗證。分數不是事實真偽判定、投資建議或市場預測準確率。自動抓取、AI 報告、背景分析與其他舊版功能尚未啟用。</p>
        <p>這不是私人儲存空間：任何知道分析識別碼的人都能讀回成果。請勿提交密碼、秘密或個人資料。</p>
      </aside>
      {error && <div className="manual-error" role="alert">{error}</div>}
      <div className="manual-grid">
        <section className="manual-panel">
          <div className="manual-section-heading"><span>01</span><div><h2>提供證據</h2><p>只在按下評分後提交，不會自動啟動分析。</p></div></div>
          <form onSubmit={submit}>
            <fieldset disabled={!ready || busy}>
              <div className="manual-fields-two">
                <label>資產<select name="coin" defaultValue="BTC"><option>BTC</option><option>ETH</option><option>SOL</option><option>BNB</option><option>XRP</option><option>ARB</option></select></label>
                <label>來源類型<select name="kind" defaultValue="news"><option value="news">新聞</option><option value="social">社群</option><option value="regulatory">監管資訊</option><option value="price">價格資料</option><option value="onchain">鏈上資料</option></select></label>
              </div>
              <label>評估問題<input name="query" required maxLength={1000} placeholder="你希望評估什麼？" /></label>
              <label>要評估的主張<textarea name="claim" required maxLength={4000} rows={2} placeholder="請貼入一項完整主張" /></label>
              <label>證據原文<textarea name="evidence" required maxLength={8000} rows={4} placeholder="人工提供的來源原文；系統不會自動讀取網址" /></label>
              <div className="manual-fields-two">
                <label>來源名稱<input name="source" required maxLength={200} placeholder="例：某媒體／資料來源" /></label>
                <label>證據發布時間<input name="timestamp" type="datetime-local" required /></label>
              </div>
              <label>來源網址（選填）<input name="url" type="url" maxLength={2000} placeholder="https://…（僅保存，不自動開啟）" /></label>
              <label>你確認的獨立佐證來源（選填）<textarea name="independent" maxLength={2000} rows={2} placeholder="每行一個來源；請勿把同一來源重複列入" /><small>人工聲明，不代表系統已證實來源獨立。</small></label>
              <button className="manual-primary" type="submit">{busy ? '正在處理…' : ready ? '執行評分並保存' : '正在確認服務…'}<span aria-hidden="true">↗</span></button>
            </fieldset>
          </form>
        </section>
        <div className="manual-results-column">
          <section className="manual-panel manual-result" aria-live="polite" aria-busy={busy}>
            <div className="manual-section-heading"><span>02</span><div><h2>可解釋的結果</h2><p>只有服務確認持久化後，才顯示已保存。</p></div></div>
            {!result ? <div className="manual-empty"><span aria-hidden="true">◎</span><h3>等待你的證據</h3><p>提交後，這裡會顯示真實規則分數與各分項。沒有預先生成或示意的成果。</p></div> : <>
              <p className="manual-saved">✓ 已保存，可依識別碼重新讀回</p>
              {result.claims.map((claim, index) => <article className="manual-claim" key={index}>
                <p className="manual-score"><strong>{(claim.trust * 100).toFixed(1)}</strong><span>/ 100<br />規則信任分數</span></p>
                <p className="manual-claim-text">{claim.text}</p>
                <dl className="manual-components">{Object.entries(claim.components).map(([key, number]) => <div key={key}><dt>{labels[key] || key}</dt><dd>{number.toFixed(3)}</dd></div>)}</dl>
                {claim.manip_flags.length > 0 && <p className="manual-flags">可疑用語標記：{claim.manip_flags.join('、')}（非操縱行為判定）</p>}
              </article>)}
              <dl className="manual-metadata"><dt>分析識別碼</dt><dd>{result.run_id}</dd><dt>建立時間</dt><dd>{result.created_at}</dd><dt>核心版本</dt><dd>{result.kernel_version}</dd></dl>
              <section className="manual-stored-input" aria-label="已保存的原始證據">
                <h3>本次成果保存的原始證據</h3>
                <p>以下內容來自已保存成果，不是目前表單中的值。</p>
                <dl className="manual-metadata"><dt>資產</dt><dd>{result.input.coin}</dd><dt>評估問題</dt><dd>{result.input.query}</dd></dl>
                {result.input.claims.map((claim, index) => <article key={index}>
                  <dl className="manual-metadata">
                    <dt>主張</dt><dd>{claim.text}</dd><dt>來源</dt><dd>{claim.document.source} · {claim.document.kind}</dd>
                    <dt>發布時間</dt><dd>{claim.document.timestamp}</dd><dt>來源網址（未自動查核）</dt>
                    <dd>{/^https?:\/\//i.test(claim.document.url) ? <a href={claim.document.url} target="_blank" rel="noreferrer">{claim.document.url}</a> : claim.document.url || '未提供'}</dd>
                    <dt>證據原文</dt><dd className="manual-evidence-text">{claim.document.text}</dd>
                    <dt>人工提供的獨立佐證</dt><dd>{claim.independent_sources.length ? claim.independent_sources.join('、') : '未提供'}</dd>
                  </dl>
                </article>)}
              </section>
              {result.limitations.length > 0 && <ul className="manual-limitations">{result.limitations.map((item, index) => <li key={index}>{item}</li>)}</ul>}
            </>}
          </section>
          <section className="manual-panel manual-readback">
            <h2>讀回已保存成果</h2><p>請保留識別碼。本版本不公開列出其他人的成果。</p>
            <label>分析識別碼<input value={runId} onChange={event => setRunId(event.target.value)} maxLength={128} autoComplete="off" placeholder="貼入上次的識別碼" /></label>
            <button type="button" onClick={() => { void load() }} disabled={!ready || busy || !runId.trim()}>讀取成果</button>
          </section>
        </div>
      </div>
    </main>
    <footer className="manual-footer">TRUSTFORGE · TRACE THE EVIDENCE. UNDERSTAND THE LIMITS.</footer>
  </div>
}
