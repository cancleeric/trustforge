// @vitest-environment jsdom

// #1433 AC3：跨 rail 不得重複/衝突渲染同一信任分數——#1432 的修法
// （scoreInRail）在此釘死：右軌可見時星系圖不得再渲染分數 readout，
// 右軌收合（窄視埠）時星系圖必須保留分數，行動版不成為零分數頁面。
import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import CurrencyGalaxy from './CurrencyGalaxy'
import { buildGalaxyModel } from '../lib/hermesData'
import type { OverviewData } from '../lib/types'
import { HermesI18nProvider } from './hermesI18n'

function liveModel() {
  return buildGalaxyModel({
    coins: [{ coin: 'BTC', trust_score: 0.59, generated_at: '2026-12-14T00:00:00Z' }],
  } as unknown as OverviewData)
}

function renderGalaxy(scoreInRail: boolean, model = liveModel()) {
  return render(
    <HermesI18nProvider>
      <CurrencyGalaxy
        model={model}
        selectedId={model.coins[0].id}
        hoveredId={null}
        focusPulse={false}
        onSelect={vi.fn()}
        onHover={vi.fn()}
        scoreInRail={scoreInRail}
      />
    </HermesI18nProvider>,
  )
}

function scoreTokenCount(container: HTMLElement): number {
  // 分數 readout 的形態是「<score>/100」或 telemetry 列的「信任分數 <score>/100」；
  // 用 /100 結尾的文字節點計數，不受語系 label 影響。
  const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT)
  let count = 0
  let node
  while ((node = walker.nextNode())) {
    if (/\/\s*100/.test(node.textContent ?? '')) count += 1
  }
  return count
}

describe('CurrencyGalaxy score dedup across rails (#1433 AC3)', () => {
  it('renders no score readout when the right rail owns the score (scoreInRail)', () => {
    const { container } = renderGalaxy(true)
    expect(scoreTokenCount(container)).toBe(0)
  })

  it('keeps the score readout when the rail is collapsed (mobile stays scored)', () => {
    const { container } = renderGalaxy(false)
    expect(scoreTokenCount(container)).toBeGreaterThan(0)
    expect(screen.getByText('59')).toBeInTheDocument()
  })

  it('shows no fabricated score when the overview has no live snapshot', () => {
    const { container } = renderGalaxy(false, buildGalaxyModel(null))
    expect(scoreTokenCount(container)).toBe(0)
    expect(screen.getAllByText('無即時資料').length).toBeGreaterThan(0)
    expect(container).not.toHaveTextContent(/59|57|56/)
    const coreStar = container.querySelector('.hermes-core-star') as HTMLElement
    expect(coreStar).toHaveAttribute('data-score-state', 'no-data')
    expect(coreStar.style.animation).toBe('none')
  })

  it('labels econ as a visual scale, not a market weight', () => {
    renderGalaxy(false)
    expect(screen.getByText('視覺比例')).toBeInTheDocument()
    expect(screen.queryByText('市場權重')).not.toBeInTheDocument()
    expect(screen.getAllByTitle('僅控制星體的視覺大小，不是市場權重或市值').length).toBeGreaterThan(0)
  })
})

it('WP05 auxiliary galaxy keeps exactly one stable button per coin with no rotating target', () => {
  const onSelect = vi.fn()
  const { container } = render(<HermesI18nProvider><CurrencyGalaxy auxiliary model={buildGalaxyModel(null)} selectedId="btc" hoveredId={null} focusPulse={false} onSelect={onSelect} onHover={vi.fn()} /></HermesI18nProvider>)
  const buttons = screen.getAllByRole('button')
  expect(buttons).toHaveLength(5)
  expect(buttons[0]).toHaveAttribute('aria-pressed', 'true')
  fireEvent.click(buttons[1])
  expect(onSelect).toHaveBeenCalledExactlyOnceWith('eth')
  expect(container.querySelector('.hermes-core-star')).toBeNull()
  expect(container.querySelector('[inert], [aria-hidden="true"]')).toBeNull()
  expect(scoreTokenCount(container)).toBe(0)
})
