import { useRef, useState } from 'react'

/** 同步占用请求对应的键，组件用快照显示忙碌状态；成功或失败都释放该键。 */
export function usePendingKeys<Key>() {
  const inFlight = useRef(new Set<Key>())
  const [pending, setPending] = useState<Set<Key>>(() => new Set())

  async function run<Result>(key: Key, action: () => Promise<Result>) {
    if (inFlight.current.has(key)) return
    inFlight.current.add(key)
    setPending(new Set(inFlight.current))
    try {
      return await action()
    } finally {
      inFlight.current.delete(key)
      setPending(new Set(inFlight.current))
    }
  }
  return { pending, run }
}
