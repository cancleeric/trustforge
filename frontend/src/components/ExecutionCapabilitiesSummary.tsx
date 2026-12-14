import { useId } from 'react'
import { useHermesLocaleOptional } from '../hermes/hermesI18n'
import { normalizeExecutionCapabilities, type CapabilityScope } from '../lib/executionCapabilities'
import { executionCapabilityMessages } from '../lib/executionCapabilitiesI18n'

/** Pure presentation of the displayed response, never current provider settings. */
export default function ExecutionCapabilitiesSummary({ value, execution, scope = 'single' }: {
  value?: unknown; execution?: unknown; scope?: CapabilityScope
}) {
  const copy = executionCapabilityMessages(useHermesLocaleOptional())
  const headingId = useId()
  const summary = normalizeExecutionCapabilities(value, { execution, scope })
  const cap = summary.value
  const steps = [
    ['extraction', copy.extraction], ['stance', copy.stance], ['narration', copy.narration],
  ] as const
  return (
    <section aria-labelledby={headingId} className="tf-readable min-w-0 rounded-lg border border-tf-border bg-tf-card p-4 text-sm text-tf-text2" data-testid="execution-capabilities-summary">
      <h3 id={headingId} className="font-semibold text-tf-text">{copy.title}</h3>
      <p className="mt-1">{copy.intro}</p>
      <dl className="mt-3 grid grid-cols-1 gap-2 sm:grid-cols-2">
        <div className="min-w-0 rounded border border-tf-border p-2">
          <dt>{copy.data}</dt>
          <dd className="mt-1 font-semibold text-tf-text" data-testid="capability-data">{copy.dataStatus[cap.data.status]}</dd>
        </div>
        {steps.map(([name, label]) => (
          <div key={name} className="min-w-0 rounded border border-tf-border p-2">
            <dt>{label}</dt>
            <dd className="mt-1 font-semibold text-tf-text" data-testid={`capability-${name}`}>{copy.stepStatus[cap[name].status]}</dd>
          </div>
        ))}
      </dl>
      {summary.notice && <p className="mt-3" data-testid="capability-notice">{copy[summary.notice]}</p>}
      {cap.reason_codes.map(reason => (
        reason === 'result_adoption_unverified' || reason === 'ambiguous_execution_scope'
          ? <p key={reason} className="mt-3">{copy[reason]}</p> : null
      ))}
      {summary.unknownReason && <p className="mt-3">{copy.unknownReason}</p>}
      <div className="mt-3 border-t border-tf-border pt-3">
        <p className="font-semibold text-tf-text">{copy.requested}</p>
        <p className="mt-1">{copy.requestData}：{copy.dataRequest[cap.requested.data_mode]}</p>
        <p>{copy.requestModel}：{copy.modelRequest[cap.requested.llm_mode]}</p>
      </div>
      <details className="mt-3">
        <summary className="cursor-pointer text-tf-link">{copy.callDetails}</summary>
        <p className="mt-2">{copy.callHint}</p>
        <ul className="mt-2 space-y-1">
          {steps.map(([name, label]) => (
            <li key={name}>{label}：{cap[name].model_invoked === null ? copy.callUnknown : cap[name].model_invoked ? copy.called : copy.notCalled}</li>
          ))}
        </ul>
      </details>
      <p className="mt-3 text-tf-muted">{copy.byok}</p>
    </section>
  )
}
