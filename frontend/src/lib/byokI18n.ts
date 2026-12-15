import type { HermesLocale } from '../hermes/hermesI18n'

const zh = {
  title: 'LLM 解讀', subtitle: '使用自己的金鑰，自付供應商費用；僅供獨立解讀，不更新正式分析或信任分數。',
  disabled: '目前使用者金鑰解讀已停用', loading: '處理中…', unavailable: '暫時無法取得 BYOK 狀態',
  provider: '供應商', key: 'API key（僅本頁記憶體）', discover: '驗證金鑰並載入模型',
  model: '模型', choose: '請選擇模型', test: '測試連線（不生成）',
  installerKey: '使用此安裝已儲存於伺服器的金鑰；金鑰不會回傳到頁面。',
  metadata: '連線／金鑰已通過；生成權限尚未測試。模型清單不保證可聊天或有餘額。',
  question: '你的問題', evidence: '附上此頁公開證據摘錄（未另行核實）', noEvidence: '目前沒有可附加的此頁證據；僅提供一般問題解讀。',
  consent: '我同意把問題與勾選的摘錄送至所選第三方，費用由此 key 帳號負擔；OpenRouter 可能轉交下游供應商。',
  send: '送出一次解讀', clear: '清除金鑰與本頁解讀', clearStored: '清除本頁解讀', cancel: '取消本次請求', close: '關閉',
  result: '獨立 LLM 解讀・正式分析與信任分數不變', unknown: '用量未知', general: '一般問題，未擷取新資料',
  excerpt: '使用者提供的此頁摘錄，未另行核實', warning: '取消或逾時仍可能產生費用；不會自動重試。',
  byok_disabled: '目前使用者金鑰解讀已停用', invalid_request: '請檢查輸入與當次付費同意。',
  invalid_key: '供應商拒絕認證或存取。', model_not_available: '目前模型清單沒有此模型。',
  provider_rate_limited: '供應商限制請求，未自動重試。', provider_unavailable: '供應商暫時無法使用，未自動重試。',
  provider_timeout_unknown: '結果未知，可能已產生費用，未自動重試。', invalid_provider_response: '供應商回覆無法安全顯示。',
  server_busy: '解讀服務忙碌，請稍後手動再試。',
}
const en: Record<keyof typeof zh, string> = {
  title: 'LLM interpretation', subtitle: 'Use your own key and pay your provider for independent interpretation only. Formal analysis and trust scores stay unchanged.',
  disabled: 'User-key interpretation is currently disabled', loading: 'Working…', unavailable: 'BYOK status unavailable',
  provider: 'Provider', key: 'API key (page memory only)', discover: 'Verify key and load models', model: 'Model', choose: 'Choose a model',
  test: 'Test connection (no generation)', metadata: 'Connection/key accepted; generation access is not tested. Catalog presence does not guarantee chat support or credit.',
  installerKey: 'Using the key stored by this installation on the server; the key is not returned to the page.',
  question: 'Your question', evidence: 'Include public page excerpts (not independently verified)', noEvidence: 'No page evidence available; general question interpretation only.',
  consent: 'I consent to sending the question and selected excerpts to this third party, billed to this key account. OpenRouter may forward to downstream providers.',
  send: 'Send one interpretation', clear: 'Clear key and page interpretation', clearStored: 'Clear page interpretation', cancel: 'Cancel request', close: 'Close',
  result: 'Independent LLM interpretation · formal analysis and trust scores unchanged', unknown: 'Usage unknown', general: 'General question; no new research',
  excerpt: 'User-supplied page excerpt, not independently verified', warning: 'Cancel/timeout may still incur charges. No automatic retries.',
  byok_disabled: 'User-key interpretation is currently disabled', invalid_request: 'Check inputs and current payment consent.',
  invalid_key: 'Provider denied authentication or access.', model_not_available: 'Model absent from the current catalog.',
  provider_rate_limited: 'Provider rate limited the request. No automatic retry.', provider_unavailable: 'Provider unavailable. No automatic retry.',
  provider_timeout_unknown: 'Unknown outcome; charges may apply. No automatic retry.', invalid_provider_response: 'Provider response cannot be safely displayed.',
  server_busy: 'Interpretation service busy. Try again manually later.',
}
export function byokMessages(locale: HermesLocale) { return locale === 'en' ? en : zh }
