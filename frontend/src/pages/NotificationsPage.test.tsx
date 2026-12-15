// @vitest-environment jsdom
import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import NotificationsPage from './NotificationsPage'

describe('NotificationsPage', () => {
  it('does not present mock trust alerts as live notifications', () => {
    const { container } = render(<NotificationsPage />)
    expect(screen.getByRole('status')).toHaveTextContent('目前沒有可驗證的通知事件')
    expect(screen.getByText(/尚未接入後端通知事件流/)).toBeInTheDocument()
    expect(screen.queryByText(/BTC 信任分下降 62/)).not.toBeInTheDocument()
    expect(screen.queryByText(/SOL 分析完成/)).not.toBeInTheDocument()
    expect(screen.queryByText(/Continuous engine · live/)).not.toBeInTheDocument()
    expect(container).not.toHaveTextContent(/\blive\b/i)
  })
})
