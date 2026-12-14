import { useEffect, useState, type RefObject } from 'react'
import { Link } from 'react-router-dom'
import CoinSelect from './CoinSelect'
import { useHermesI18n } from '../hermes/hermesI18n'
import { defaultQuestionTypeForFocus, isAnalysisFocusId } from '../lib/analysisTaxonomy'
import { isCompetitionCoin, pickCompetitionQuestion, type RandomSource } from '../lib/competitionQuestionPicker'

export interface QueryValues {
  coin: string
  type: string
  mode: string
  q: string
}

// 這五個是「分析角度」。N69 之後它是這張表單唯一的下拉，並同時決定送給
// 後端的 question_type（映射見下方 onChange，與後端 analysis_flow.MODES 同源）。
const ANALYSIS_MODES = [
  { value: 'risk', labelKey: 'qcModeRisk' },
  { value: 'sentiment', labelKey: 'qcModeSentiment' },
  { value: 'fundamentals', labelKey: 'qcModeFundamentals' },
  { value: 'news', labelKey: 'qcModeNews' },
  { value: 'catalyst', labelKey: 'qcModeCatalyst' },
] as const

interface Props {
  initial: QueryValues
  onSubmit: (values: QueryValues) => void
  disabled?: boolean
  random?: RandomSource
  focusRefs?: { question: RefObject<HTMLTextAreaElement | null>; submit: RefObject<HTMLButtonElement | null> }
}

// 單幣分析的預設問題文字——跟 `AnalyzePage.tsx::paramsFromSearch` 是同一份
// 字面字串（刻意不跨檔 export：避免這個元件檔案混雜 component 以外的 value
// export 而失去 react-refresh 資格，比照 `ComparePage.tsx::defaultQuery`
// 同樣選擇就地各自一份、非共用 import）。
function defaultAnalyzeQuery(coin: string): string {
  return `分析${coin}近期市場狀況，整合多源資料`
}

export default function QueryConsole({ initial, onSubmit, disabled = false, random = Math.random, focusRefs }: Props) {
  const { t } = useHermesI18n()
  const [coin, setCoin] = useState(initial.coin)
  const [type, setType] = useState(initial.type)
  const [mode, setMode] = useState(initial.mode)
  const [q, setQ] = useState(initial.q)
  // 使用者是否手動編輯過問題欄——一旦編輯過，換幣就不再覆蓋掉他打的字；
  // 「送出/瀏覽器上下頁」會在下方 effect 裡重置，視為開啟一輪新的表單狀態。
  const [queryEdited, setQueryEdited] = useState(false)
  // 瀏覽器上下頁（或外部導覽帶新的 coin/type/q 進來）：URL 是唯一事實來源，
  // 把整個表單（含 queryEdited 旗標）重新對齊，避免可見控件跟網址/報告脫節。
  useEffect(() => {
    setCoin(initial.coin)
    setType(initial.type)
    setMode(initial.mode)
    setQ(initial.q)
    setQueryEdited(false)
  }, [initial.coin, initial.mode, initial.type, initial.q])

  function handleCoinChange(next: string) {
    setCoin(next)
    if (!queryEdited) setQ(defaultAnalyzeQuery(next))
  }

  return (
    <form
      className="hermes-clip flex flex-col gap-3 rounded-lg border border-tf-border bg-tf-card p-4"
      onSubmit={(e) => {
        e.preventDefault()
        if (disabled) return
        onSubmit({ coin, type, mode, q })
      }}
    >
      <div className="border-b border-tf-border pb-3">
        <p className="font-mono text-xs font-semibold uppercase text-tf-link">Run configuration</p>
        <h2 className="mt-1 text-sm font-semibold text-tf-text">{t('qcHeading')}</h2>
        <p className="mt-1 text-xs text-tf-muted">{t('qcSubtext')}</p>
      </div>
      <CoinSelect id="qc-coin" value={coin} onChange={handleCoinChange} />
      <div>
        {/* N69：這裡原本也有一顆「官方題型」下拉（多源整合／假設驗證／比較分析），
            已移除，理由與 HermesLeftRail 同一條——`docs/competition/
            COMPETITION-OFFICIAL.md` 那節的標題就是**「範例題型」**，同份文件並
            寫明「比賽當日從題目池抽 1 題 + 指定幣種，現場公布，無法預知」。
            三種是主辦方舉的例子，不是可出題的範圍；做成三選一是把示例當限制。
            ⚠️ 這顆特別容易漏掉：QueryConsole 不只是 /analyze 的表單，在
            **≤560px 它就是手機唯一的輸入口**（hermes.css 的 `@media
            (max-width:560px)` 隱藏 left-rail，並刻意保留中央 QueryConsole）。
            只改左軌等於只修好桌機，手機使用者照樣被三選一擋住。
            題型改由分析角度推導（`defaultQuestionTypeForFocus`，與後端
            `analysis_flow.MODES` 同源，analysisTaxonomy.test.ts 綁住兩邊）。 */}
        <label className="mb-1 block text-xs font-semibold text-tf-muted" htmlFor="qc-type">
          {t('qcModeLabel')}
        </label>
        <select
          id="qc-type"
          value={mode}
          onChange={(e) => {
            const next = e.target.value
            setMode(next)
            // N69：題型不再由使用者選，改由角度推導，所以這裡無條件跟著換。
            // （原本有一個 `typeEdited` 旗標擋覆蓋，題型下拉移除後它永遠是
            // false，留著只會讓人以為還有「使用者自選題型」這條路。）
            if (isAnalysisFocusId(next)) setType(defaultQuestionTypeForFocus(next))
          }}
          className="w-full rounded border border-tf-border bg-tf-bg px-2 py-1.5 text-sm text-tf-text"
        >
          {ANALYSIS_MODES.map((mode) => (
            <option key={mode.value} value={mode.value}>
              {t(mode.labelKey)}
            </option>
          ))}
        </select>
        {type === 'comparison' && (
          <p className="mt-1 text-[0.68rem] text-tf-muted">{t('qtypeComparisonHint')}</p>
        )}
        <p className="mt-1 text-[0.68rem] text-tf-muted">
          {t('qcComparePrefix')}
          {/* N60：全路由掃描量到這條連結只有 33x14（en 是 104x14），低於 24px 最小
              點擊目標。它是句中行內連結，WCAG 2.5.8 的 inline 例外本來就豁免，所以
              「不改」也是合規的；但行內元素的 padding 一樣參與命中測試，而負 margin
              把 line box 抵銷回原值，於是可以純賺——高度 14→24，版面一個 px 都不動
              （沒有背景/邊框，底線仍貼在 baseline）。不是為了讓掃描器閉嘴，是 430px
              下拇指真的比較好按。 */}
          <Link to="/compare" className="-my-[5px] py-[5px] text-tf-link underline">
            {t('qcCompareLinkLabel')}
          </Link>
          {t('qcComparePeriod')}
        </p>
      </div>
      <div>
        <div className="mb-1 flex min-w-0 flex-wrap items-center justify-between gap-2">
          <label className="block text-xs font-semibold text-tf-muted" htmlFor="qc-q">
            {t('qcQuestionLabel')}
          </label>
          <button
            type="button"
            disabled={!isCompetitionCoin(coin)}
            aria-describedby="qc-question-picker-hint"
            className="max-w-full rounded border border-tf-border px-2 py-1 text-left text-xs text-tf-link hover:bg-tf-bg"
            onClick={() => {
              if (!isCompetitionCoin(coin)) return
              setQ(pickCompetitionQuestion(coin, random).query)
              setQueryEdited(true)
            }}
          >
            {t('competitionQuestionPicker')}
          </button>
        </div>
        <span id="qc-question-picker-hint" className="sr-only">
          {t('competitionQuestionPickerHint')}
        </span>
        <textarea
          ref={focusRefs?.question}
          id="qc-q"
          value={q}
          onChange={(e) => {
            setQ(e.target.value)
            setQueryEdited(true)
          }}
          rows={3}
          className="w-full resize-none rounded border border-tf-border bg-tf-bg px-2 py-1.5 text-sm text-tf-text"
        />
      </div>
      <button
        ref={focusRefs?.submit}
        type="submit"
        disabled={disabled}
        className="rounded-[8px] px-5 py-[13px] text-[13px] font-bold tracking-[0.06em] text-tf-bg hover:opacity-90"
        style={{ background: 'linear-gradient(135deg,var(--color-tf-accent),#3bc0c8)', boxShadow: '0 0 20px rgba(77,216,224,0.25)' }}
      >
        {t('qcSubmit')} <span className="tf-num opacity-70">&#8594;</span>
      </button>
    </form>
  )
}
