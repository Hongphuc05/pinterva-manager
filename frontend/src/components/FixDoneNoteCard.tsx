import { useState } from 'react'
import { AlertTriangle, Loader2 } from 'lucide-react'
import { apiFetch } from '../api/client'
import { fixDoneNoteError, FIX_DONE_MAX } from '../utils/fixDoneNote'

export type FixDoneNoteRequest = {
  message: string | null
  requested_at: string
}

/**
 * Admin: Printerval refused to take the order out of Fix for want of "Đã sửa gì" (or refused the note sent).
 * The Admin writes it here; Tacahu sends the order to Review again with it.
 */
export function FixDoneNoteCard({ orderId, request, onDone }: { orderId: string; request: FixDoneNoteRequest; onDone: () => void }) {
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function send() {
    const problem = fixDoneNoteError(note)
    if (problem) {
      setError(problem)
      return
    }
    setBusy(true)
    setError(null)
    try {
      await apiFetch(`/orders/${orderId}/printerval-fix-done-note`, {
        method: 'POST',
        body: JSON.stringify({ note: note.trim(), request_id: crypto.randomUUID() }),
      })
      onDone()
    } catch (caught: any) {
      setError(caught?.message || 'Không gửi được.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="space-y-2 rounded-xl border border-red-200 bg-red-50/70 p-4 text-xs" aria-label="Ghi Đã sửa gì">
      <h3 className="flex items-center gap-1.5 font-bold text-red-900">
        <AlertTriangle className="h-4 w-4 text-red-600" />
        Printerval cần ghi "Đã sửa gì" để chuyển đơn khỏi Fix
      </h3>
      {request.message && <p className="text-slate-700">{request.message}</p>}
      <textarea
        aria-label="Đã sửa gì"
        value={note}
        onChange={(event) => setNote(event.target.value)}
        maxLength={FIX_DONE_MAX}
        rows={3}
        placeholder="Mô tả ngắn đã sửa những gì theo yêu cầu fix (từ 10 ký tự), có thể dán link ảnh/file"
        className="w-full rounded-lg border border-slate-300 bg-white p-2 text-xs focus:border-red-500 focus:outline-none"
      />
      {error && <p className="rounded bg-white px-2 py-1 text-red-700">{error}</p>}
      <button
        type="button"
        disabled={busy}
        onClick={() => void send()}
        className="inline-flex items-center gap-1 rounded-lg bg-red-600 px-3 py-1.5 font-bold text-white hover:bg-red-700 disabled:opacity-50"
      >
        {busy && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
        Lưu và gửi lại Review
      </button>
    </section>
  )
}
