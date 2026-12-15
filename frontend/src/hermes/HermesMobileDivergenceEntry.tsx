import GlossaryTerm from '../components/GlossaryTerm'
import { HERMES_CYAN, HERMES_RED, NO_DATA_COLOR, type SelectedDerivation } from '../lib/hermesData'
import type { CrossSourceSignal } from '../lib/types'
import { useHermesI18n } from './hermesI18n'

interface HermesMobileDivergenceEntryProps {
  derivation: SelectedDerivation
  crossSignal?: CrossSourceSignal | null
  onOpen: () => void
}

export default function HermesMobileDivergenceEntry({ derivation, crossSignal, onOpen }: HermesMobileDivergenceEntryProps) {
  const { t } = useHermesI18n()
  const summary = crossSignal?.summary ?? t('crossSignalUnavailable')
  const color = crossSignal?.type === 'divergence' ? HERMES_RED
    : crossSignal ? HERMES_CYAN : NO_DATA_COLOR
  const dim = crossSignal?.type === 'divergence' ? 'rgba(255,95,95,.14)'
    : crossSignal ? 'rgba(77,216,224,.13)' : derivation.divDim
  const border = crossSignal?.type === 'divergence' ? 'rgba(255,95,95,.45)'
    : crossSignal ? 'rgba(77,216,224,.4)' : derivation.divBd

  return (
    <aside className="hermes-mobile-divergence hermes-clip" aria-label={t('divergence')} style={{ background: dim, border: `1px solid ${border}` }}>
      <div className="hermes-mobile-divergence-heading">
        <span aria-hidden="true" style={{ color }}>⚠</span>
        <GlossaryTerm term="divergence" label={t('divergence')} compact />
      </div>
      <p>{summary}</p>
      <button type="button" onClick={onOpen}>{t('tapReview')} →</button>
    </aside>
  )
}
