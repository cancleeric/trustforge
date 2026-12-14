import ScoreContext from './ScoreContext'
import type { AnalyzeData } from '../lib/types'
import { useHermesI18n } from '../hermes/hermesI18n'

/** A plain summary of the last viewed report, never a conclusion derived from overview scores. */
export default function HermesBeginnerNarrative({ data = null, coin = 'BTC', beginnerMode = true }: { data?: AnalyzeData | null; coin?: string; beginnerMode?: boolean }) {
  const { t } = useHermesI18n()
  const report = data?.report.coin.toUpperCase() === coin.toUpperCase() ? data.report : null
  const reasons = report?.key_basis.map(item => item.claim || item.explanation).filter(Boolean) ?? []
  const shownReasons = reasons.length ? reasons : report?.facts.concat(report.inferences) ?? []
  return (
    <section className={`${beginnerMode ? 'hermes-beginner-narrative ' : ''}hermes-report-summary`} aria-label={t('homeReportTitle')}>
      <h2>{t('homeReportTitle')} · {coin}</h2>
      {report ? <>
        <p className="hermes-report-context">{t('homeReportQuestion')}{report.question}</p>
        <p className="hermes-report-context">{t('homeReportTime')}{report.generated_at || t('homeReportTimeUnknown')}
           · run {data?.execution?.run_id || t('homeReportTimeUnknown')}
        </p>
        <ScoreContext className="[@media(width>900px)]:hidden" showScore score={typeof report.confidence === 'number' ? Math.round(report.confidence * 100) : null} generatedAt={report.generated_at} coin={report.coin} />
        <h3>{report.market_judgment || t('homeReportNoConclusion')}</h3>
        {report.decision_state === 'abstain' && <p>{t('beginnerResultInsufficientData')}</p>}
        <h3>{t('homeReportReasons')}</h3>
        {shownReasons.length ? <ul>{shownReasons.slice(0, 3).map((reason, index) => <li key={index}>{reason}</li>)}</ul> : <p>{t('homeReportNoReasons')}</p>}
        <h3>{t('homeReportLimits')}</h3>
        <p>{report.limits[0] || t('homeReportNoLimits')}</p>
        <details open={!beginnerMode}>
          <summary>{t('homeReportExpand')}</summary>
          <h3>{t('homeReportReasons')}</h3>
          {shownReasons.length ? <ul>{shownReasons.map((reason, index) => <li key={index}>{reason}</li>)}</ul> : <p>{t('homeReportNoReasons')}</p>}
          <h3>{t('homeReportLimits')}</h3>
          {report.limits.length ? <ul>{report.limits.map((limit, index) => <li key={index}>{limit}</li>)}</ul> : <p>{t('homeReportNoLimits')}</p>}
          <h3>{t('beginnerResultNextStepLabel')}</h3>
          <ul>{report.could_flip.concat(report.contrarian).map((item, index) => <li key={index}>{item}</li>)}</ul>
        </details>
      </> : <p>{t('homeReportEmpty')}</p>}
    </section>
  )
}
