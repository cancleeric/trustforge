// 通知中心（/notifications）：後端通知事件流尚未接入，因此不可用設計稿
// 示範告警冒充即時通知。保留誠實的空狀態；真正接上 SSE/polling API 後才
// 顯示事件。
export default function NotificationsPage() {
  return (
    <main className="mx-auto flex max-w-3xl flex-col gap-5 px-4 py-6 sm:px-6" style={{ background: 'radial-gradient(ellipse at 50% 0%,var(--color-tf-bg-hero) 0%,var(--color-tf-bg) 72%)', minHeight: 'calc(100vh - 57px)' }}>
      <div className="border-b border-tf-border pb-4">
        <p className="font-mono text-xs font-semibold uppercase text-tf-link">Notification center · not connected</p>
        <h1 className="mt-1 text-2xl font-bold text-tf-text">通知中心</h1>
        <p className="mt-1 text-sm text-tf-text2">此頁尚未接入後端通知事件流。</p>
      </div>

      <div className="hermes-clip rounded-lg border border-tf-border bg-tf-card p-6 text-center" role="status">
        <p className="font-semibold text-tf-text">目前沒有可驗證的通知事件</p>
        <p className="mt-2 text-sm text-tf-text2">信任分變化、來源異常與系統事件在後端事件流接入前不會顯示；此頁不包含示範資料，也不代表連續引擎正在發送即時通知。</p>
      </div>
    </main>
  )
}
