// "Đã sửa gì": required to resubmit a Fix (same rule as the server, app/application/fix_done_note.py).
export const FIX_DONE_MIN = 10
export const FIX_DONE_MAX = 1000

export function fixDoneNoteError(raw: string | null | undefined): string | null {
  const note = String(raw ?? '').replace(/\r\n?/g, '\n').trim()
  if (!note) return `Hãy ghi "Đã sửa gì" (từ ${FIX_DONE_MIN} ký tự, hoặc dán link ảnh/file đã sửa)`
  const length = Array.from(note).length
  if (length > FIX_DONE_MAX) return `"Đã sửa gì" tối đa ${FIX_DONE_MAX} ký tự (đang ${length})`
  if (/https?:\/\/\S/i.test(note) || Array.from(note.replace(/\s+/g, ' ')).length >= FIX_DONE_MIN) return null
  return `"Đã sửa gì" quá ngắn: ghi từ ${FIX_DONE_MIN} ký tự trở lên, hoặc dán link ảnh/file đã sửa`
}
