import { tierOf } from '../lib/hermesData'
import { useHermesI18n } from '../hermes/hermesI18n'

/** Validate the report's written calendar date before timezone conversion can normalize it. */
function hasValidReportTime(value: string): boolean {
  const date = value.match(/^\d{4}-\d{2}-\d{2}(?=T| |$)/)?.[0]
  if (!date || !Number.isFinite(Date.parse(value))) return false
  const day = new Date(`${date}T00:00:00Z`)
  return Number.isFinite(day.getTime()) && day.toISOString().slice(0, 10) === date
}

/** Pure context for the displayed raw trust score (0–100), never calibrated completeness. */
export default function ScoreContext({ score, generatedAt, coin, showScore = false, className = '' }: {
  score?: number | null; generatedAt?: string | null; coin: string; showScore?: boolean; className?: string
}) {
  const { t } = useHermesI18n()
  const known = typeof score === 'number' && Number.isFinite(score) && score >= 0 && score <= 100
  const tier = known ? tierOf(score) : null
  const time = generatedAt && hasValidReportTime(generatedAt) ? generatedAt : t('homeReportTimeUnknown')
  return (
    <div className={`tf-readable text-tf-muted ${className}`} data-testid="score-context">
      {showScore && <p>{t('trustScore')}: {known ? score : '—'} / 100</p>}
      <p>{t('scoreBandCurrent')}: {tier === null ? t('homeReportTimeUnknown') : tier === 'healthy' ? t('highTrust') : tier === 'moderate' ? t('moderateTrust') : t('lowTrust')}</p>
      <p>{t('scoreBands')}</p>
      <p>{t('scoreBandsMeaning')}</p>
      <p>{t('homeReportTime')}{time}</p>
      <a className="inline-flex min-h-6 items-center text-tf-link underline" href={`/history?coin=${encodeURIComponent(coin.toUpperCase())}&days=7`}>{t('scoreHistoryEntry', { coin: coin.toUpperCase() })}</a>
      <p>{t('scoreHistoryIndependent')}</p>
    </div>
  )
}
