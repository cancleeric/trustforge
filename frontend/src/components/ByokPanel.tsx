import { useCallback, useEffect, useRef, useState } from 'react'
import { useHermesLocaleOptional } from '../hermes/hermesI18n'
import { BYOK_ERRORS, BYOK_PROVIDERS, byokRequest, type ByokEvidence, type ByokMetadata, type ByokModels, type ByokNarrative, type ByokProvider } from '../lib/byok'
import { byokMessages } from '../lib/byokI18n'
import './byok.css'

export default function ByokPanel({ evidence }: { evidence?: ByokEvidence }) {
  const m = byokMessages(useHermesLocaleOptional())
  const [available, setAvailable] = useState<boolean | null>(null)
  const [provider, setProvider] = useState<ByokProvider>('deepseek')
  const [installerProvider, setInstallerProvider] = useState<ByokProvider | null>(null)
  const [ownKeyMode, setOwnKeyMode] = useState(false)
  const [key, setKey] = useState('')
  const [models, setModels] = useState<ByokModels['models']>([])
  const [model, setModel] = useState('')
  const [question, setQuestion] = useState('')
  const [includeEvidence, setIncludeEvidence] = useState(false)
  const [consent, setConsent] = useState(false)
  const [status, setStatus] = useState('')
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState<(ByokNarrative & { receivedAt: number }) | null>(null)
  const active = useRef<AbortController | null>(null)
  const generation = useRef(0)
  const keyValid = /^[!-~]{1,4096}$/.test(key)
  const usingInstallerKey = Boolean(available && installerProvider && provider === installerProvider && !ownKeyMode)
  const installerUsable = Boolean(usingInstallerKey && installerProvider === provider && !key)
  const keyAvailable = keyValid || installerUsable
  const cancel = useCallback(() => { generation.current++; active.current?.abort(); active.current = null; setBusy(false) }, [])
  const clear = useCallback(() => { cancel(); setKey(''); setModel(''); setModels([]); setConsent(false); setResult(null); setStatus(''); setQuestion(''); setIncludeEvidence(false) }, [cancel])
  useEffect(() => {
    const controller = new AbortController()
    const timer = window.setTimeout(() => { controller.abort(); setStatus('unavailable') }, 35000)
    byokRequest<ByokMetadata>('providers', controller.signal).then(data => {
      if (!controller.signal.aborted) {
        const matches = data.providers.length === 3 && BYOK_PROVIDERS.every(p => data.providers.some(v => v.id === p.id && v.origin === p.origin))
        setAvailable(data.enabled === true && matches)
        const installer = data.installer_key?.available && data.installer_key.provider &&
          BYOK_PROVIDERS.some(p => p.id === data.installer_key?.provider)
          ? data.installer_key.provider as ByokProvider : null
        setInstallerProvider(installer)
        setOwnKeyMode(false)
        if (installer) setProvider(installer)
      }
    }).catch(() => { if (!controller.signal.aborted) setStatus('unavailable') }).finally(() => window.clearTimeout(timer))
    const hide = () => { controller.abort(); clear(); setAvailable(false); setInstallerProvider(null); setOwnKeyMode(false) }
    window.addEventListener('pagehide', hide)
    return () => { controller.abort(); window.clearTimeout(timer); cancel(); window.removeEventListener('pagehide', hide) }
    // Each mount owns credentials; no shared store or persistent state.
  }, [clear, cancel])
  const evidenceSignature = JSON.stringify(evidence)
  useEffect(() => { cancel(); setResult(null); setConsent(false); setIncludeEvidence(false) }, [evidenceSignature, cancel])

  function switchKeyMode(useOwnKey: boolean) {
    if (!installerProvider || useOwnKey === ownKeyMode) return
    cancel()
    setOwnKeyMode(useOwnKey)
    setKey('')
    setModels([])
    setModel('')
    setConsent(false)
    setResult(null)
    setStatus('')
    if (!useOwnKey) setProvider(installerProvider)
  }

  async function run(action: 'models' | 'test' | 'narrative') {
    if (active.current || !available || !keyAvailable) return
    const controller = new AbortController()
    active.current = controller
    const id = ++generation.current
    setBusy(true); setStatus(''); setResult(null)
    const timer = window.setTimeout(() => controller.abort(), 35000)
    const body = action === 'models' ? { provider } : action === 'test' ? { provider, model } : {
      provider, model, question, confirm_paid: consent,
      ...(includeEvidence && evidence ? { evidence_context: evidence } : {}),
    }
    const requestKey = usingInstallerKey ? '' : key
    if (action === 'narrative') setConsent(false)
    try {
      if (action === 'narrative') {
        const value = await byokRequest<ByokNarrative>(action, controller.signal, requestKey, body)
        if (generation.current === id) setResult({ ...value, receivedAt: Date.now() })
      } else {
        const value = await byokRequest<ByokModels>(action, controller.signal, requestKey, body)
        if (generation.current === id) {
          if (action === 'models') { setModels(value.models); setModel(''); setConsent(false) }
          setStatus('metadata')
        }
      }
    } catch (error) {
      if (generation.current === id) {
        const code = error instanceof Error && BYOK_ERRORS.includes(error.message as typeof BYOK_ERRORS[number]) ? error.message : 'provider_timeout_unknown'
        setStatus(code)
        if (code === 'byok_disabled') { clear(); setAvailable(false); setInstallerProvider(null); setOwnKeyMode(false) }
      }
    } finally {
      window.clearTimeout(timer)
      if (generation.current === id) { active.current = null; setBusy(false) }
    }
  }
  const message = status in m ? m[status as keyof typeof m] : ''
  return <section className="byok-panel" aria-label={m.title}>
    <h2>{m.title}</h2><p>{m.subtitle}</p>
    {available !== true ? <p role="status">{message || (available === false ? m.disabled : m.loading)}</p> : <>
      {installerProvider ? <div className="byok-key-source" role="group" aria-label={m.keySource}>
        <button type="button" className="tf-action tf-action-secondary" aria-pressed={!ownKeyMode} onClick={() => switchKeyMode(false)}>{m.useInstallerKey}</button>
        <button type="button" className="tf-action tf-action-secondary" aria-pressed={ownKeyMode} onClick={() => switchKeyMode(true)}>{m.useOwnKey}</button>
      </div> : null}
      <label>{m.provider}<select aria-label={m.provider} value={provider} disabled={usingInstallerKey} onChange={e => { clear(); setProvider(e.target.value as ByokProvider) }}>
        {BYOK_PROVIDERS.map(p => <option key={p.id} value={p.id}>{p.label}</option>)}
      </select></label>
      <p>{BYOK_PROVIDERS.find(p => p.id === provider)?.origin}</p>
      {usingInstallerKey ? <p>{m.installerKey}</p> : <>
        <label>{m.key}<input type="password" value={key} autoComplete="off" autoCapitalize="none" spellCheck={false} maxLength={4096}
          onChange={e => { cancel(); setKey(e.target.value); setModels([]); setModel(''); setConsent(false); setResult(null); setStatus(e.target.value && !/^[!-~]{1,4096}$/.test(e.target.value) ? 'invalid_request' : '') }} /></label>
        <p>{m.ownKeyNote}</p>
      </>}
      <button type="button" className="tf-action tf-action-secondary" disabled={busy || !keyAvailable} onClick={() => void run('models')}>{m.discover}</button>
      <label>{m.model}<select aria-label={m.model} value={model} disabled={!models.length} onChange={e => { cancel(); setModel(e.target.value); setConsent(false); setResult(null); setStatus('') }}>
        <option value="">{m.choose}</option>{models.map(p => <option key={p.id} value={p.id}>{p.label}</option>)}
      </select></label>
      <button type="button" className="tf-action tf-action-secondary" disabled={busy || !keyAvailable || !model} onClick={() => void run('test')}>{m.test}</button>
      <label>{m.question}<textarea value={question} maxLength={2000} onChange={e => { cancel(); setResult(null); setQuestion(e.target.value); setConsent(false) }} /></label>
      {evidence ? <label className="byok-check"><input type="checkbox" checked={includeEvidence} disabled={busy} onChange={e => { setIncludeEvidence(e.target.checked); setConsent(false) }} />{m.evidence}</label> : <p>{m.noEvidence}</p>}
      <label className="byok-check"><input type="checkbox" checked={consent} disabled={busy} onChange={e => setConsent(e.target.checked)} />{m.consent}</label>
      <button type="button" className="tf-action tf-action-primary" disabled={busy || !keyAvailable || !model || !question.trim() || !consent} onClick={() => void run('narrative')}>{m.send}</button>
      {busy && <button type="button" className="tf-action tf-action-secondary" onClick={() => { cancel(); setConsent(false); setStatus('provider_timeout_unknown') }}>{m.cancel}</button>}
      <button type="button" className="tf-action tf-action-danger" onClick={clear}>{usingInstallerKey ? m.clearStored : m.clear}</button>
      <p role="status" aria-live="polite">{busy ? m.loading : message}</p>
      <p>{m.warning}</p>
      {result && <article className="byok-result"><h3>{m.result}</h3>
        <p>{result.provider} · {result.requested_model} → {result.returned_model} · {new Date(result.receivedAt).toLocaleTimeString()}</p>
        <p>{result.context_origin === 'user_supplied_page_excerpt' ? m.excerpt : m.general}</p>
        <p>{result.usage_status === 'known' ? JSON.stringify(result.usage) : m.unknown}</p>
        <div style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{result.text}</div>
      </article>}
    </>}
  </section>
}

export function ByokDialog({ onClose, evidence }: { onClose: () => void; evidence?: ByokEvidence }) {
  const ref = useRef<HTMLDialogElement>(null)
  const m = byokMessages(useHermesLocaleOptional())
  useEffect(() => { const dialog = ref.current; if (dialog && !dialog.open) dialog.showModal() }, [])
  const close = () => { ref.current?.close(); onClose() }
  return <dialog ref={ref} className="byok-dialog" aria-label={m.title} onCancel={event => { event.preventDefault(); close() }} onClose={onClose}>
    <button type="button" className="tf-action tf-action-secondary" onClick={close} autoFocus>{m.close}</button><ByokPanel evidence={evidence} />
  </dialog>
}
