import { CONTEXTUAL_NAVIGATION, WORKSPACE_NAVIGATION, navigationGroupLabel, navigationPurpose } from '../lib/workspaceNavigation'
import { Fragment, useEffect, useRef, useState } from 'react'
import HermesBeginnerNarrative from '../components/HermesBeginnerNarrative'
import type { AnalyzeData } from '../lib/types'
import { createPortal } from 'react-dom'
import { modeLabel, useHermesI18n } from './hermesI18n'
import DiandianAvatar from '../components/DiandianAvatar'
import type { AnalysisQuestionContext } from '../lib/endpoints'
import { BEGINNER_INTENTS, type AnalysisModeId } from '../lib/beginnerExperience'
import type { AnalysisFocusId } from '../lib/analysisTaxonomy'
import type { HermesWorkspaceModule } from './HermesModuleDeck'
import { pickCompetitionQuestion, type RandomSource } from '../lib/competitionQuestionPicker'
import type { CoinSymbol } from '../lib/constants'
import { GoalsContent } from '../pages/GoalsPage'
import { useNavigationDisclosure } from '../lib/useNavigationDisclosure'
import { byokMessages } from '../lib/byokI18n'

/** N70（CEO：「把選單功能放到最左邊」「能按的都移到左邊欄」）：
 *  頂欄過去同時承載顯示與操作，一般使用者掃不出哪些能按。導覽與四個開關
 *  全部搬進這裡的 `hermes-rail-controls`；頂欄只留顯示（見 HermesTopBar）。
 *  市場遙測則反向搬上頂欄，做成點擊展開的摘要膠囊。
 *
 *  ⚠️ 手機注意：`hermes.css` 的 `@media (max-width:560px)` 原本對
 *  `[data-region='left-rail']` 下 `display:none !important`——照舊的話所有搬進來
 *  的控制項在 ≤560px 會整組消失。N70 改成 `display:contents` 讓
 *  導覽保留，並在窄螢幕由頂欄下方的按鈕展開（見 hermes.css）。
 *  改這裡之前先確認手機路徑還在。 */
interface HermesLeftRailProps {
  hermesMessage: string
  hasOrder: boolean
  /** N70：分析角度。**已不是使用者的選擇**——由 HermesDashboard 從題目文字
   *  推導（`recommendAnalysisMode`），`?mode=` 深連結優先。這裡只拿來顯示
   *  「本次用哪個角度」。它仍決定送給後端的 question_type（對應表
   *  `defaultQuestionTypeForFocus` 與後端 `analysis_flow.MODES` 同源，
   *  由 analysisTaxonomy.test.ts 綁住）。存 id 不存翻譯後的 label。 */
  focus: AnalysisFocusId
  query: string
  coin: CoinSymbol
  report?: AnalyzeData | null
  onCoinSelect?: (coin: string) => void
  submitLabel: string
  disabled?: boolean
  /** N70：從頂欄搬下來的操作項。 */
  activeModule?: HermesWorkspaceModule | null
  onModuleSelect?: (id: HermesWorkspaceModule) => void
  onHome?: () => void
  onBeginnerModeChange?: (v: boolean) => void
  reducedMotion?: boolean
  onReducedMotionToggle?: () => void
  byokOpen?: boolean
  onByok?: () => void
  onHelp?: () => void
  onToggleShip?: () => void
  diandianAnalyzing?: boolean
  onDiandianClick?: () => void
  questionContext?: AnalysisQuestionContext | null
  onRecallQuestion?: (question: string) => void
  onQuery: (v: string) => void
  onPickCompetitionQuestion?: (v: string) => void
  onSubmit: () => void
  beginnerMode?: boolean
  onChooseIntent?: (mode: AnalysisModeId, question: string) => void
  random?: RandomSource
}

// N70：兩顆下拉（官方題型 N69／分析角度 N70）都移除後，共用的 SELECT_* 樣式
// 常數也一併刪掉——留著會讓人以為左軌還有下拉。

export default function HermesLeftRail({
  hermesMessage, hasOrder, focus, query, coin, submitLabel,
  onQuery, onPickCompetitionQuestion, onSubmit, disabled = false,
  questionContext = null, onRecallQuestion,
  beginnerMode = false, onChooseIntent,
  activeModule = null, onModuleSelect, onHome, onBeginnerModeChange,
  reducedMotion = false, onReducedMotionToggle, onHelp, onToggleShip, onByok, byokOpen = false,
  diandianAnalyzing = false, onDiandianClick,
  report = null, onCoinSelect,
  random = Math.random,
}: HermesLeftRailProps) {
  const { t, locale } = useHermesI18n()
  const byok = byokMessages(locale)
  const navigation = useNavigationDisclosure()
  const [goalsOpen, setGoalsOpen] = useState(false)
  const goalsTriggerRef = useRef<HTMLButtonElement>(null)
  const goalsDialogRef = useRef<HTMLElement>(null)
  // N70：從 HermesTopBar 原封搬過來（含 description，nav 的 tooltip/無障礙說明
  // 都靠它），只換了容器。
  const navItems = WORKSPACE_NAVIGATION.map((item) => ({
    ...item, label: t(item.label), description: navigationPurpose(item.to, locale),
  }))

  const transcriptRef = useRef<HTMLDivElement>(null)
  const transcriptDeps = `${questionContext?.conversation?.length ?? 0}|${hermesMessage}`
  useEffect(() => {
    const el = transcriptRef.current
    if (el && !reducedMotion) el.scrollTop = el.scrollHeight
  }, [transcriptDeps, reducedMotion])
  useEffect(() => {
    if (!goalsOpen) return
    const overlay = goalsDialogRef.current?.parentElement
    const trigger = goalsTriggerRef.current
    const background = [...document.body.children].filter((element) => element !== overlay)
    const previousBodyOverflow = document.body.style.overflow
    const previousBackgroundState = background.map((element) => ({
      element,
      ariaHidden: element.getAttribute('aria-hidden'),
      inert: (element as HTMLElement).inert,
    }))
    document.body.style.overflow = 'hidden'
    for (const element of background) {
      element.setAttribute('aria-hidden', 'true')
      ;(element as HTMLElement).inert = true
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setGoalsOpen(false)
        return
      }
      if (event.key !== 'Tab') return
      const focusable = [...(goalsDialogRef.current?.querySelectorAll<HTMLElement>(
        'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
      ) ?? [])].filter((element) => !element.hidden)
      if (focusable.length === 0) {
        event.preventDefault()
        goalsDialogRef.current?.focus()
        return
      }
      const first = focusable[0]
      const last = focusable[focusable.length - 1]
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault()
        last.focus()
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault()
        first.focus()
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => {
      window.removeEventListener('keydown', handleKeyDown)
      document.body.style.overflow = previousBodyOverflow
      for (const { element, ariaHidden, inert } of previousBackgroundState) {
        if (ariaHidden === null) element.removeAttribute('aria-hidden')
        else element.setAttribute('aria-hidden', ariaHidden)
        ;(element as HTMLElement).inert = inert
      }
      if (trigger?.isConnected) trigger.focus()
    }
  }, [goalsOpen])
  return (
    <>
    <div
      className="hermes-glass hermes-rail-split"
      data-region="left-rail"
      style={{
        position: 'absolute', left: 0, top: 'var(--hermes-top)', width: 'var(--hermes-rail)',
        /* N44: N41 把底部管線條的左緣縮到軌道右緣之後，軌道底下（原本被管線
           條蓋住的那條 `--hermes-bottom` 高度）就空出一塊純黑矩形——洞是我
           自己開的。修法不是把管線條還原成橫跨全寬（那又回到「管線壓在互動
           區底下」），而是讓 AI agent 互動區真的佔滿整條左側：高度從
           `calc(100% - top - bottom)` 改成 `calc(100% - top)`，貼到畫面底緣。
           管線條左緣吃 `--hermes-rail`，兩者水平不重疊，z-index 也無關。
           附帶好處：軌道多出 94~120px，composer 不再被擠在最下面。 */
        height: 'calc(100% - var(--hermes-top))', zIndex: 5,
        borderRight: '1px solid var(--color-hermes-bd)', padding: '14px 16px',
        /* display/flex-direction/gap 交給 `.hermes-rail-split`（hermes.css）：
           inline style 會贏過 class，斷點切不動，所以這三個屬性必須留在 CSS。 */
        overflowY: 'auto',
      }}
    >

      <div className="hermes-rail-menu">
      {/* N70 控制區：原本散在頂欄右半邊的所有可按項目。市場遙測（原本佔這個
          位置）反向搬到頂欄做成點擊展開的膠囊——它是狀態顯示，不是操作。 */}
      <div className="hermes-rail-navigation" onKeyDown={navigation.onKeyDown} onBlur={event => { if (!byokOpen) navigation.onBlur(event) }}>
      <button
        type="button"
        className="mobile-nav-trigger hermes-rail-nav-trigger"
        ref={navigation.triggerRef}
        aria-controls="home-navigation"
        aria-expanded={navigation.expanded}
        onClick={navigation.toggle}
      >
        <span aria-hidden="true">{navigation.expanded ? '×' : '☰'}</span>
        {t('navigation')}
      </button>
      <nav id="home-navigation" className="hermes-rail-controls" data-expanded={navigation.expanded} aria-label={t('navigation')}>
        {/* N71（CEO：「左邊選單 不像選單 再想想辦法」）：搬進來的東西是對的，
            但這一區沒有任何選單的樣子——沒有分組標題、項目是無框透明文字、
            hover 沒反應、選中只有一層極淡底色，下面五顆開關又是三種不同外觀的
            9px 小膠囊，掃過去像散落的標籤。這裡補上兩個分組標題（功能／設定），
            CSS 端把兩組都排成等節奏的整列列項、選中列加左側指示條。
            窄螢幕的展開選單沿用相同分組。 */}
        <p id="home-nav-core" className="hermes-rail-group">{navigationGroupLabel('core', locale)}</p>
        <button type="button" className="hermes-nav-item" onClick={() => { navigation.dismiss(); onHome?.() }} aria-describedby="home-nav-core" aria-pressed={activeModule === null} aria-current={activeModule === null ? 'page' : undefined}>
          {t('homeAria')}
        </button>
        {CONTEXTUAL_NAVIGATION.map((item) => (
          <a key={item.to} href={item.to} className="hermes-nav-item hermes-mobile-context-link" aria-describedby="home-nav-core">
            {locale === 'zh-TW' ? item.zh : item.en}
          </a>
        ))}
        {/* N70（CEO：「使用者要按要點的功能統一到最左邊的選單欄中」）：
            這裡原本在新手模式只留「分析」。導覽被藏起來的結果是新手模式沒有
            比較的入口——角度已改由題目推導，而推導器不會產生 comparison。
            導覽是「有哪些功能」，不是進階選項，五項一律顯示；新手模式該減的
            是版面密度，不是功能的存在。 */}
        {navItems.map((item, index) => (
          <Fragment key={item.id}>
          {item.group === 'monitoring' && (index === 0 || navItems[index - 1].group !== item.group) && <p id="home-nav-monitoring" className="hermes-rail-group">{navigationGroupLabel('monitoring', locale)}</p>}
          <button
            type="button"
            className="hermes-nav-item"
            onClick={() => { navigation.dismiss(); onModuleSelect?.(item.id) }}
            aria-pressed={activeModule === item.id}
            aria-current={activeModule === item.id ? 'page' : undefined}
            data-nav-group={item.group}
            aria-describedby={`home-nav-${item.group} home-nav-description-${item.id}`}
            aria-description={item.description}
            data-description={item.description}
          >
            {item.label}
          </button>
          <span id={`home-nav-description-${item.id}`} hidden>{item.description}</span>
          </Fragment>
        ))}
        <div className="hermes-rail-controls-sep" role="separator" />
        <p id="home-nav-secondary" className="hermes-rail-group">{navigationGroupLabel('secondary', locale)}</p>
        <button ref={goalsTriggerRef} type="button" data-nav-group="secondary" aria-describedby="home-nav-secondary" className="hermes-nav-item" onClick={() => setGoalsOpen(true)}>
          {locale === 'zh-TW' ? '🎯 專案目標' : '🎯 Goals'}
        </button>
        <a href="/carbon" data-nav-group="secondary" aria-describedby="home-nav-secondary" className="hermes-nav-item" style={{ textDecoration: 'none' }} target="_blank" rel="noopener noreferrer">
          {locale === 'zh-TW' ? '🌱 碳足跡' : '🌱 Carbon'}
        </a>
        <button type="button" className="hermes-mode-toggle" data-nav-group="secondary" aria-describedby="home-nav-secondary" onClick={() => onBeginnerModeChange?.(!beginnerMode)} aria-pressed={beginnerMode}>
          {beginnerMode ? t('beginnerModeOn') : t('beginnerModeOff')}
        </button>
        {/* N62：這顆按鈕原本掛 aria-label（「啟用低動態模式」），而 aria-label 是
            「取代」不是「補充」可見文字——螢幕閱讀器唸到的名稱跟眼睛看到的
            「動態」對不上，語音操作使用者照著唸也點不到（WCAG 2.5.3 Label in
            Name）。狀態交給 aria-pressed，動作提示留在 title。 */}
        <button type="button" className="hermes-mode-toggle" data-nav-group="secondary" aria-describedby="home-nav-secondary home-nav-motion-hint" onClick={onReducedMotionToggle} aria-pressed={reducedMotion} title={reducedMotion ? t('reducedMotionOnTitle') : t('reducedMotionOffTitle')}>
          {reducedMotion ? t('dynamicOff') : t('dynamicOn')}
        </button>
        <button type="button" className="hermes-help-toggle" data-nav-group="secondary" aria-describedby="home-nav-secondary home-nav-byok-boundary" onClick={onByok} aria-haspopup="dialog" aria-expanded={byokOpen}>{locale === 'zh-TW' ? 'LLM 解讀' : 'LLM interpretation'}</button>
        <p id="home-nav-byok-boundary" style={{ flexBasis: '100%', gridColumn: '1 / -1', margin: '0 8px 4px 12px', fontSize: 12, lineHeight: 1.5, color: 'var(--color-hermes-tx2)' }}>{byok.subtitle}</p>
        <span id="home-nav-motion-hint" hidden>{reducedMotion ? t('reducedMotionOnTitle') : t('reducedMotionOffTitle')}</span>
        <button type="button" className="hermes-help-toggle" data-nav-group="secondary" aria-describedby="home-nav-secondary" onClick={onHelp} aria-label={t('openBeginnerHelp')}>{t('helpToggle')}</button>
        {/* N70（CEO：「一樣改到左邊選單，上方只留狀態」）：艦體升級原本只在完整
            模式出現。跟導覽同一個道理——能按的一律留在左軌，新手模式減的是
            版面密度不是功能的存在，所以拿掉 `!beginnerMode` 這道門。 */}
        <button type="button" className="hermes-ship-toggle" data-nav-group="secondary" aria-describedby="home-nav-secondary" onClick={onToggleShip}>{t('shipToggle')}</button>
        {/* N72（CEO：「中文 英文 放右上，不要拿到左邊很怪」）：語言切換不是本產品
            的功能，是整個介面的全域偏好——跟導覽、模式開關擺在一起，會讓人以為
            它跟「分析什麼」同一層。這顆已搬到頂欄最右（`HermesTopBar`）。
            ⚠️ 頂欄「只留狀態」的規則對它有例外：語言是慣例位置（右上），
            這是 CEO 直接指定，不要又搬回左軌。 */}
      </nav>
      </div>
      </div>

      {/* One task composer; examples, viewed report, and conversation are progressively disclosed below. */}
      <div
        className="hermes-clip hermes-rail-chat"
        style={{ flex: 1, display: 'flex', flexDirection: 'column', minHeight: 300, overflowY: 'auto', background: 'rgba(13,20,30,.6)', border: '1px solid var(--color-hermes-bd)', borderRadius: 8, padding: 14, boxShadow: 'inset 0 0 24px rgba(77,216,224,.04)' }}
      >
        <div className="hermes-task-heading">
          <h1>{t('homeTaskTitle')}</h1>
          <label>{t('homeTaskCoin')}
            <select aria-label={t('homeTaskCoin')} value={coin} onChange={event => onCoinSelect?.(event.target.value.toLowerCase())}>
              {(['BTC', 'ETH', 'SOL', 'BNB', 'XRP'] as const).map(symbol => <option key={symbol} value={symbol}>{symbol}</option>)}
            </select>
          </label>
          <span role="status" aria-live="polite">{t('homeTaskSelected')}{coin}</span>
        </div>
        <div className="hermes-task-label-row">
          <label htmlFor="hermes-task-input">{t('order')}</label>
          <button
            type="button"
            aria-describedby="hermes-question-picker-hint"
            onClick={() => (onPickCompetitionQuestion ?? onQuery)(pickCompetitionQuestion(coin, random).query)}
          >
            {t('competitionQuestionPicker')}
          </button>
        </div>
        <span id="hermes-question-picker-hint" className="hermes-sr-only">
          {t('competitionQuestionPickerHint')}
        </span>


        <div style={{ position: 'relative', flexShrink: 0, marginBottom: 10 }}>
        <textarea
          id="hermes-task-input"
          value={query}
          onChange={(e) => onQuery(e.target.value)}
          onKeyDown={(e) => {
            // Enter 送出、Shift+Enter 換行——agent 介面的標準行為。
            // `isComposing` 必須擋：中文/日文輸入法選字時的 Enter 是「確認候選
            // 字」，不是送出，不擋就會在打字中途把半成品送出去。
            if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault()
              if (!disabled) onSubmit()
            }
          }}
          rows={3}
          /* N39: 這顆是整個主控台唯一的輸入口，卻是最容易被壓爛的一塊——左軌是
             flex column，textarea 沒有 `flex-shrink: 0`，空間一緊就被壓到比
             `rows` 還矮。實測 zh-TW 561x700 clientHeight 只剩 16px（scrollHeight
             51），一行字被切掉上下半截；1280x800 也只有 40/51。
             三件事一起改：
               flexShrink: 0  不再讓 flex 壓縮輸入框（左軌本身 overflow-y:auto，
                              空間不夠就讓軌道滾，跟 N37 同一個處理原則）
               minHeight: 74  rows=3 的實高（3×19.2 + padding 16 + border 2），
                              明確給樓地板，不依賴 `rows` 這個會被 flex 蓋掉的值
               resize: 'vertical'  原本是 'none'，使用者連手動拉大都不行；
                              要寫長一點的任務描述時這是唯一的出路
             字級 11.5→12.5：使用者在這裡打字，不是讀 telemetry。 */
          style={{ width: '100%', resize: 'vertical', flexShrink: 0, minHeight: 74, background: 'var(--color-hermes-inset)', border: '1px solid var(--color-hermes-bd2)', borderRadius: 5, color: 'var(--color-hermes-tx)', fontFamily: 'var(--font-hermes-mono)', fontSize: 12.5, lineHeight: 1.6, padding: '8px 10px' }}
        />

        <button
          className="hermes-task-submit"
          type="button"
          onClick={onSubmit}
          disabled={disabled}
          aria-label={submitLabel}
          title={submitLabel}
          style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', background: 'var(--color-hermes-amber)', border: 'none', borderRadius: 6, color: '#1a1206', fontWeight: 700, fontSize: 13, lineHeight: 1.4, padding: '8px 12px', cursor: disabled ? 'not-allowed' : 'pointer', opacity: disabled ? .55 : 1, transition: 'filter .15s, transform .08s' }}
          onMouseEnter={(e) => (e.currentTarget.style.filter = 'brightness(1.12)')}
          onMouseLeave={(e) => (e.currentTarget.style.filter = 'none')}
          onMouseDown={(e) => (e.currentTarget.style.transform = 'scale(.96)')}
          onMouseUp={(e) => (e.currentTarget.style.transform = 'none')}
        >
          {submitLabel}
        </button>
        </div>
        <div className="hermes-task-helpers">
        {beginnerMode && (
          <details className="hermes-intent-picker">
            <summary className="hermes-intent-title" style={{ cursor: 'pointer', minHeight: 24, display: 'flex', alignItems: 'center' }}>{t('whatToDo')}</summary>
            <p>{t('chooseGoal')}</p>
            <div>
              {BEGINNER_INTENTS.map((intent) => (
                <button key={intent.id} type="button" onClick={() => onChooseIntent?.(intent.mode, intent.question)} title={t(intent.descriptionKey)}>
                  <b>{t(intent.labelKey)}</b><span>{t(intent.descriptionKey)}</span>
                </button>
              ))}
            </div>
          </details>
        )}
        {!!questionContext && (
          <details style={{ flexShrink: 0, marginBottom: 10, borderTop: '1px solid var(--color-hermes-bd)', paddingTop: 7 }}>

            <summary style={{ fontSize: 9, letterSpacing: 1, color: 'var(--color-hermes-cyan)', cursor: 'pointer', minHeight: 24, display: 'flex', alignItems: 'center' }}>
              {t('similarQuestions')}
            </summary>
            <div role="note" style={{ fontSize: 9.5, lineHeight: 1.35, color: 'var(--color-hermes-amber)', margin: '5px 0' }}>
              {t('historyDisclaimer')}
            </div>

            <div style={{ maxHeight: 108, overflowY: 'auto' }}>
            {questionContext.matches.length ? questionContext.matches.slice(0, 3).map((match) => (
              <button key={match.question_id} type="button" onClick={() => onRecallQuestion?.(match.question)} title={match.answer ?? '尚無完成快照'}
                style={{ width: '100%', textAlign: 'left', background: 'transparent', border: 0, borderBottom: '1px solid var(--color-hermes-bd)', color: 'var(--color-hermes-tx2)', font: 'inherit', fontSize: 11, lineHeight: 1.4, padding: '7px 2px', minHeight: 24, cursor: 'pointer' }}>
                <b style={{ color: 'var(--color-hermes-amber)' }}>{Math.round(match.similarity * 100)}%</b> · {match.coin}/{modeLabel(match.mode, t)} · {match.question}
              </button>
            )) : (
              <div style={{ fontSize: 11, lineHeight: 1.4, color: 'var(--color-hermes-tx3)', padding: '5px 2px' }}>{t('noSimilarQuestions')}</div>
            )}
            </div>
          </details>
        )}


        <details className="hermes-task-method">
          <summary>{t('homeTaskMethod')}</summary>
        <div className="hermes-focus-derived">
          {t('derivedFocusPrefix')}{modeLabel(focus, t)}{t('derivedFocusSuffix')}
        </div>

        {beginnerMode && <div className="hermes-analysis-expectation">{t('analysisExpectationPrefix')}{modeLabel(focus, t)}{t('analysisExpectationSuffix')}</div>}
        </details>
</div>
        {!activeModule && <HermesBeginnerNarrative data={report} coin={coin} beginnerMode={beginnerMode} />}
        <details className="hermes-task-conversation">
          <summary>{t('homeTaskConversation')}</summary>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 10 }}>
          <div style={{ position: 'relative', width: 24, height: 24, flexShrink: 0, animation: 'hermes-hermes-breathe 3.2s ease-in-out infinite' }}>
            <div style={{ position: 'absolute', inset: 0, clipPath: 'polygon(50% 0,100% 25%,100% 75%,50% 100%,0 75%,0 25%)', border: '1.5px solid var(--color-hermes-amber)', animation: 'hermes-orbit-spin 9s linear infinite' }} />
            <div style={{ position: 'absolute', inset: 5, clipPath: 'polygon(50% 0,100% 25%,100% 75%,50% 100%,0 75%,0 25%)', background: 'var(--color-hermes-amber)', opacity: 0.35, animation: 'hermes-orbit-spin-rev 5s linear infinite' }} />
          </div>
          <span style={{ fontSize: 11, letterSpacing: '1.2px', color: 'var(--color-hermes-tx)' }}>HERMES</span>
          <span style={{ fontSize: 9, color: 'var(--color-hermes-cyan)', background: 'rgba(77,216,224,.13)', border: '1px solid rgba(77,216,224,.4)', borderRadius: 3, padding: '1px 6px' }}>{t('online')}</span>
        </div>

        <div
          ref={transcriptRef}
          aria-label={t('agentOutput')}
            style={{ flex: 1, minHeight: 0, overflowY: 'auto', display: 'flex', flexDirection: 'column', gap: 10, marginBottom: 10, paddingRight: 2 }}
        >
          {(() => {
            const history = (questionContext?.conversation ?? [])
              .filter((msg, i, arr) => i === 0 || msg.role !== arr[i - 1].role || msg.content !== arr[i - 1].content)
            const bubbles = history.map((msg) => ({ key: msg.message_id, role: msg.role, text: msg.content, latest: false }))
            // 最新回覆有可能已經是 conversation 的最後一則（後端回寫），重複
            // 顯示同一句話會讓人以為 HERMES 說了兩次，所以只在不同時才補上。
            const lastHermes = [...history].reverse().find((m) => m.role === 'hermes')
            if (hermesMessage && lastHermes?.content !== hermesMessage) {
              bubbles.push({ key: 'latest', role: 'hermes', text: hermesMessage, latest: true })
            } else if (bubbles.length) {
              bubbles[bubbles.length - 1].latest = bubbles[bubbles.length - 1].role === 'hermes'
            }
            // 還沒有任何往返時，把待送出的指令當成使用者的第一顆泡泡，讓畫面
            // 一開始就是對話的樣子，而不是一行 `> risk: …` 的 log。
            if (!bubbles.length && hasOrder) bubbles.push({ key: 'pending', role: 'user', text: query || modeLabel(focus, t), latest: false })
            return bubbles.map((b) => {
              const mine = b.role !== 'hermes'
              return (
                <div key={b.key} style={{ alignSelf: mine ? 'flex-end' : 'flex-start', maxWidth: '92%', flexShrink: 0 }}>
                  {!mine && <div style={{ fontSize: 9, letterSpacing: 1, color: b.latest ? 'var(--color-hermes-amber)' : 'var(--color-hermes-tx3)', marginBottom: 3 }}>HERMES</div>}
                  <div
                    style={{
                      background: mine ? 'rgba(40,64,90,.35)' : 'var(--color-hermes-inset)',
                      border: `1px solid ${b.latest ? 'var(--color-hermes-amber)' : mine ? 'var(--color-hermes-bd2)' : 'var(--color-hermes-bd)'}`,
                      borderRadius: mine ? '8px 8px 2px 8px' : '2px 8px 8px 8px',
                      padding: '9px 11px',
                      fontSize: 12.5,
                      lineHeight: 1.6,
                      color: mine ? 'var(--color-hermes-tx2)' : 'var(--color-hermes-tx)',
                      overflowWrap: 'anywhere',
                    }}
                  >
                    {b.text}
                  </div>
                </div>
              )
            })
          })()}
        </div>
        </details>
      </div>
      <DiandianAvatar isAnalyzing={diandianAnalyzing} onClick={onDiandianClick} />
    </div>
    {goalsOpen && createPortal(
      <div
        className="hermes-goals-modal-overlay"
        data-hermes-goals-overlay
        role="presentation"
        onMouseDown={(event) => {
          if (event.target === event.currentTarget) setGoalsOpen(false)
        }}
      >
        <section
          ref={goalsDialogRef}
          className="hermes-goals-modal"
          role="dialog"
          aria-modal="true"
          aria-label={locale === 'zh-TW' ? '專案目標' : 'Project goals'}
          tabIndex={-1}
        >
          <button
            type="button"
            className="hermes-goals-modal-close"
            onClick={() => setGoalsOpen(false)}
            aria-label={locale === 'zh-TW' ? '關閉專案目標' : 'Close project goals'}
            autoFocus
          >
            ×
          </button>
          <GoalsContent embedded />
        </section>
      </div>,
      document.body,
    )}
    </>
  )
}
