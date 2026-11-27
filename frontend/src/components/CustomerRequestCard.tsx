import { useState } from 'react'
import { Loader2 } from 'lucide-react'
import { apiFetch } from '../api/client'

export type CustomerRequestQuestion = {
  delivery_note: string
  requested_at: string
}

/**
 * Admin: the buyer left a note on the order and Printerval will not take it to Review until someone says
 * whether the design was changed to follow it. Printerval records who answered.
 */
export function CustomerRequestCard({
  orderId,
  question,
  onDone,
}: {
  orderId: string
  question: CustomerRequestQuestion
  onDone: () => void
}) {
  const [saidYes, setSaidYes] = useState(false)
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function send(answer: 'yes' | 'no') {
    if (answer === 'yes' && note.replace(/\s+/g, ' ').trim().length < 3) {
      setError('Ghi đã sửa gì theo ghi chú (từ 3 ký tự)')
      return
    }
    setBusy(true)
    setError(null)
    try {
      await apiFetch(`/orders/${orderId}/printerval-customer-request`, {
        method: 'POST',
        body: JSON.stringify({ answer, note: answer === 'yes' ? note.trim() : null, request_id: crypto.randomUUID() }),
      })
      onDone()
    } catch (caught: any) {
      setError(caught?.message || 'Không gửi được.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="space-y-2 rounded-xl border border-amber-300 bg-amber-50 p-4 text-xs" aria-label="Ghi chú riêng của khách">
      <h3 className="font-bold text-amber-900">Printerval hỏi: đơn có ghi chú riêng của khách</h3>
      <p className="text-slate-700">
        Design có <b>sửa</b> theo đúng chữ khách viết dưới đây không? Trả lời xong, đơn được gửi lại Review.
      </p>
      <p className="max-h-40 overflow-auto whitespace-pre-wrap rounded-lg border border-amber-200 bg-white p-2 text-sm text-slate-900">
        {question.delivery_note || '(Printerval không gửi kèm ghi chú)'}
      </p>
      <p className="text-slate-500">
        Ghi chú giao hàng, địa chỉ, lời chúc, size, chữ gõ bừa: chọn <b>Không</b>. Chỉ chọn <b>Có</b> khi đã in thêm hoặc đổi
        tên, số, chữ, màu, hình theo ghi chú này (file khi đó chỉ dùng cho đơn này).
      </p>
      <div className="flex flex-wrap gap-2">
        <button
          type="button"
          disabled={busy}
          onClick={() => void send('no')}
          className="inline-flex items-center gap-1 rounded-lg bg-emerald-600 px-3 py-1.5 font-bold text-white hover:bg-emerald-700 disabled:opacity-50"
        >
          {busy && !saidYes && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
          Không, design chung cho mọi đơn
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={() => setSaidYes(true)}
          className="rounded-lg border border-amber-400 bg-white px-3 py-1.5 font-bold text-amber-800 hover:bg-amber-100 disabled:opacity-50"
        >
          Có, đã sửa theo ghi chú
        </button>
      </div>
      {saidYes && (
        <div className="space-y-1.5">
          <textarea
            aria-label="Đã sửa gì theo ghi chú"
            value={note}
            onChange={(event) => setNote(event.target.value)}
            maxLength={500}
            rows={2}
            placeholder="Đã sửa gì theo ghi chú, ví dụ: in tên Jude + số 7 sau lưng"
            className="w-full rounded-lg border border-slate-300 bg-white p-2 text-xs focus:border-amber-500 focus:outline-none"
          />
          <button
            type="button"
            disabled={busy}
            onClick={() => void send('yes')}
            className="inline-flex items-center gap-1 rounded-lg bg-amber-600 px-3 py-1.5 font-bold text-white hover:bg-amber-700 disabled:opacity-50"
          >
            {busy && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
            Xác nhận Có và gửi lại Review
          </button>
        </div>
      )}
      {error && <p className="rounded bg-white px-2 py-1 text-red-700">{error}</p>}
      <p className="text-slate-500">Printerval ghi lại tài khoản và giờ trả lời.</p>
    </section>
  )
}
