import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { fixDoneNoteError } from '../utils/fixDoneNote'
import { FixDoneNoteCard } from './FixDoneNoteCard'

describe('fixDoneNoteError (same rule as the server)', () => {
  it('needs 10 characters with whitespace runs counted once, or a link, and at most 1000', () => {
    expect(fixDoneNoteError('')).toMatch(/Đã sửa gì/)
    expect(fixDoneNoteError('sửa màu')).toMatch(/quá ngắn/)
    expect(fixDoneNoteError('a    b    c')).toMatch(/quá ngắn/)
    expect(fixDoneNoteError('Sửa lại font tên ở mặt trước')).toBeNull()
    expect(fixDoneNoteError('https://prnt.sc/abc')).toBeNull()
    expect(fixDoneNoteError('x'.repeat(1001))).toMatch(/tối đa/)
  })
})

describe('FixDoneNoteCard', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn(() => Promise.resolve({ ok: true, status: 200, json: async () => ({ ok: true }) })))
  })

  it('lets the Admin write the note and sends the order to Review again', async () => {
    const onDone = vi.fn()
    render(<FixDoneNoteCard orderId="o1" request={{ message: 'Mô tả phải kèm link design', requested_at: '2026-11-03T07:28:00Z' }} onDone={onDone} />)
    expect(screen.getByText('Mô tả phải kèm link design')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: /Lưu và gửi lại Review/ }))
    expect(await screen.findByText(/Đã sửa gì/, { selector: 'p' })).toBeInTheDocument()
    expect(fetch).not.toHaveBeenCalled()

    fireEvent.change(screen.getByRole('textbox', { name: 'Đã sửa gì' }), { target: { value: 'Sửa font, https://drive.google.com/x' } })
    fireEvent.click(screen.getByRole('button', { name: /Lưu và gửi lại Review/ }))
    await waitFor(() => expect(onDone).toHaveBeenCalled())
    const [url, init] = (fetch as any).mock.calls[0]
    expect(url).toBe('/api/orders/o1/printerval-fix-done-note')
    expect(JSON.parse(init.body).note).toBe('Sửa font, https://drive.google.com/x')
  })
})
