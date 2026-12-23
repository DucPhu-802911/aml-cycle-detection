import { useEffect, useEffectEvent, useState } from 'react'

/**
 * A field that answers at once and commits its value (to the URL) after a pause. The field follows
 * the committed value when that changes from outside (Back, Reset), but never while the user types.
 */
export function useDraft<T>(value: T, commit: (v: T) => void, ms = 400) {
  const [draft, setDraft] = useState(value)
  const [seen, setSeen] = useState(value)
  const [sent, setSent] = useState(value)
  if (value !== seen) {
    setSeen(value)
    if (value !== sent) {
      setSent(value)
      setDraft(value)
    }
  }
  const send = useEffectEvent((v: T) => {
    setSent(v)
    commit(v)
  })
  useEffect(() => {
    if (draft === sent) return
    const t = setTimeout(() => send(draft), ms)
    return () => clearTimeout(t)
  }, [draft, sent, ms])
  return [draft, setDraft] as const
}
