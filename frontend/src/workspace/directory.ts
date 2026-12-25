import { useEffect, useRef, useState } from 'react'
import type { ID, Page } from '../api/types'
import { errorText } from '../api/workspace'

type ReadPage<T> = (offset: number, signal: AbortSignal) => Promise<Page<T>>

export async function readPages<T>(read: ReadPage<T>, signal: AbortSignal) {
  const items: T[] = []
  for (let offset = 0; !signal.aborted;) {
    const page = await read(offset, signal)
    items.push(...page.items)
    if (!page.has_more) return items
    if (page.limit <= 0 || offset + page.limit > 10_000) throw new Error('Too many directory pages.')
    offset += page.limit
  }
  signal.throwIfAborted()
  return items
}

export function useDirectory<T>(read: ReadPage<T>, revision: number) {
  const [state, setState] = useState<{ read: ReadPage<T>; revision: number; items: T[] | null; issue: string }>()
  useEffect(() => {
    const controller = new AbortController()
    readPages(read, controller.signal).then(
      (items) => { if (!controller.signal.aborted) setState({ read, revision, items, issue: '' }) },
      (error: unknown) => { if (!controller.signal.aborted) setState({ read, revision, items: null, issue: errorText(error) }) },
    )
    return () => controller.abort()
  }, [read, revision])
  return state?.read === read && state.revision === revision ? state : { items: null, issue: '' }
}

type Detail<T> = { value: T; issue?: never } | { issue: string; value?: never }

export function useDirectoryDetails<T>(items: readonly { id: ID }[] | null,
  read: (id: ID, signal: AbortSignal) => Promise<T>, revision: number) {
  const cache = useRef<{ read: typeof read; revision: number; rows: Map<ID, Detail<T>> }>(null)
  const [state, setState] = useState<{ read: typeof read; revision: number; rows: Map<ID, Detail<T>> }>()
  useEffect(() => {
    if (!items?.length) return
    if (!cache.current || cache.current.revision !== revision || cache.current.read !== read) {
      cache.current = { read, revision, rows: new Map() }
    }
    const { rows } = cache.current
    const pending = items.filter(({ id }) => !rows.has(id))
    const controller = new AbortController()
    async function worker() {
      while (pending.length && !controller.signal.aborted) {
        const { id } = pending.shift()!
        let detail: Detail<T>
        try { detail = { value: await read(id, controller.signal) } }
        catch (error) { detail = { issue: errorText(error) } }
        if (controller.signal.aborted) return
        rows.set(id, detail)
        setState({ read, revision, rows: new Map(rows) })
      }
    }
    void Promise.all(Array.from({ length: Math.min(4, pending.length) }, worker))
    return () => controller.abort()
  }, [items, read, revision])
  return state?.read === read && state.revision === revision ? state.rows : undefined
}

export function matchesSearch(query: string, ...values: (string | null | undefined)[]) {
  const text = values.filter(Boolean).join(' ').toLowerCase()
  return query.toLowerCase().trim().split(/\s+/).every((term) => text.includes(term))
}
