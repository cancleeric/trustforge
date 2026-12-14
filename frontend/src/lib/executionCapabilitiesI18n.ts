import type { HermesLocale } from '../hermes/hermesI18n'

const zh = {
  title: '本報告的分析方式',
  intro: '只描述這份報告附帶的記錄；未知不代表未執行。',
  data: '資料來源', extraction: '主張抽取', stance: '立場分類', narration: '報告敘事',
  dataStatus: { sample: '示範資料', cache: '快取資料', official: '官方資料', mixed: '混合來源', unknown: '未知' },
  stepStatus: { rules: '規則處理', cached: '重用既有結果', model: '模型處理', mixed: '混合處理', not_run: '未執行', unknown: '未知' },
  requested: '送出時的請求（不代表實際執行）',
  requestData: '資料請求', requestModel: '敘事請求',
  dataRequest: { sample: '示範資料', live: '非示範資料', unknown: '未知' },
  modelRequest: { off: '關閉模型敘事', bedrock: '模型敘事（Bedrock）', unknown: '未知' },
  missing: '此回應未提供可用的分析方式記錄，無法確認實際處理方式。',
  invalid: '分析方式記錄無法辨識，先以未知顯示；原報告與限制仍保留。',
  conflict: '執行引用與這份回應不一致，無法確認分析方式的歸屬。',
  result_adoption_unverified: '尚無足夠的結果採用記錄，實際處理方式仍未知。',
  ambiguous_execution_scope: '共用執行記錄無法歸屬到這一份報告，分析方式維持未知。',
  unknownReason: '提供了無法辨識的原因；不據此推定處理方式。',
  callDetails: '查看模型呼叫記錄',
  callHint: '觀察到呼叫不代表結果已採用或成功，也不代表信任分數已更新。',
  called: '記錄到模型呼叫', notCalled: '記錄為未呼叫模型', callUnknown: '呼叫情況未知',
  byok: '個人金鑰的獨立解讀另列，不會回寫這份報告或信任分數。',
}

const en: typeof zh = {
  title: 'How this report was analyzed',
  intro: 'Describes records supplied with this report only. Unknown does not mean not performed.',
  data: 'Data source', extraction: 'Claim extraction', stance: 'Stance classification', narration: 'Report narration',
  dataStatus: { sample: 'Sample data', cache: 'Cached data', official: 'Official data', mixed: 'Mixed sources', unknown: 'Unknown' },
  stepStatus: { rules: 'Rule-based', cached: 'Reused results', model: 'Model-based', mixed: 'Mixed processing', not_run: 'Not performed', unknown: 'Unknown' },
  requested: 'Requested at submission (not actual execution)',
  requestData: 'Data request', requestModel: 'Narration request',
  dataRequest: { sample: 'Sample data', live: 'Non-sample data', unknown: 'Unknown' },
  modelRequest: { off: 'Model narration off', bedrock: 'Model narration (Bedrock)', unknown: 'Unknown' },
  missing: 'This response provides no usable analysis-mode record, so actual processing is unknown.',
  invalid: 'The analysis-mode record is not recognized. Status stays unknown; the report and its limits remain available.',
  conflict: 'The execution reference conflicts with this response, so the analysis mode cannot be attributed.',
  result_adoption_unverified: 'The record does not establish which results were adopted. Actual processing remains unknown.',
  ambiguous_execution_scope: 'A shared execution record cannot be attributed to this report. Analysis mode remains unknown.',
  unknownReason: 'An unrecognized reason was supplied. No processing mode is inferred from it.',
  callDetails: 'View model-call records',
  callHint: 'An observed call does not establish adoption, success, or an updated trust score.',
  called: 'Model call recorded', notCalled: 'Recorded as no model call', callUnknown: 'Model-call status unknown',
  byok: 'Personal-key interpretation stays separate and does not update this report or its trust score.',
}

export function executionCapabilityMessages(locale: HermesLocale) { return locale === 'en' ? en : zh }
