import type { CoinSourceFreshness, SourceFreshnessReading } from '../lib/sourceFreshness'
import type { HermesLocale } from './hermesI18n'
import './sourceFreshness.css'

interface SourceFreshnessSummaryProps {
  summary: CoinSourceFreshness
  reading: SourceFreshnessReading
  locale: HermesLocale
}

export default function SourceFreshnessSummary({ summary, reading, locale }: SourceFreshnessSummaryProps) {
  const zh = locale === 'zh-TW'
  const checked = reading.receivedAt !== null && Number.isFinite(reading.receivedAt) && reading.receivedAt >= 0
    ? new Date(reading.receivedAt) : null
  const validCheck = checked !== null && Number.isFinite(checked.getTime()) ? checked : null
  const labels = zh ? ['新鮮', '過期', '缺席'] : ['Fresh', 'Stale', 'Missing']
  const errorMessage = reading.failed
    ? reading.data
      ? zh ? '本次檢查失敗；顯示上次成功結果。' : 'This check failed; showing the last successful result.'
      : zh ? '來源快照檢查暫時無法使用。' : 'Source snapshot checks are unavailable.'
    : null
  const unknownMessage = reading.checking && !reading.data
    ? zh ? '正在檢查來源快照…' : 'Checking source snapshots…'
    : summary.state === 'unknown' && summary.reason === 'invalid'
      ? zh ? '快照格資料無法判讀。' : 'Snapshot cell data could not be read.'
      : summary.state === 'unknown' && summary.reason === 'untracked'
        ? zh ? '尚無此幣種的追蹤快照格資料。' : 'No tracked snapshot cell data is available for this coin.'
        : zh ? '尚未取得快照狀態。' : 'Snapshot status has not been obtained.'

  return (
    <section className="source-freshness-summary" aria-label={`${summary.coin} ${zh ? '來源快照' : 'source snapshots'}`} aria-busy={reading.checking && !reading.data}>
      <header>
        <h2>{summary.coin} · {zh ? '來源快照格' : 'Source snapshot cells'}</h2>
        <p>{zh ? 'TTL 追蹤格，非供應商／當次掃描量。' : 'TTL-tracked cells, not providers or this run’s scan count.'}</p>
      </header>
      {summary.state === 'ready' ? (
        <dl aria-label={zh ? `${summary.total} 個追蹤格` : `${summary.total} tracked cells`}>
          {[summary.fresh, summary.stale, summary.missing].map((count, index) => (
            <div key={labels[index]}><dt>{labels[index]}</dt><dd>{count}</dd></div>
          ))}
        </dl>
      ) : <p className="source-freshness-unknown">{unknownMessage}</p>}
      <p className="source-freshness-check">
        {zh ? '最近成功檢查：' : 'Last successful check: '}
        {validCheck
          ? <time dateTime={validCheck.toISOString()}>{validCheck.toLocaleTimeString(zh ? 'zh-TW' : 'en-US')}</time>
          : zh ? '尚無' : 'None'}
        {reading.checking && reading.data && <span> · {zh ? '檢查中' : 'Checking'}</span>}
      </p>
      {errorMessage && <p className="source-freshness-warning" role="status">{errorMessage}</p>}
      {summary.state === 'ready' && summary.degraded && <p className="source-freshness-warning">{zh ? '快取讀取降級；格數仍依此回應，並非來源即時連線證明。' : 'Cache reads are degraded; these cells do not prove live source connectivity.'}</p>}
      {summary.state === 'ready' && summary.missing === summary.total && <p className="source-freshness-note">{zh ? '尚無來源快照；缺席不代表供應商故障。' : 'No source snapshots yet; missing cells do not mean provider failures.'}</p>}
    </section>
  )
}
