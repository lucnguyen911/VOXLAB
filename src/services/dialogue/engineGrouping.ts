/**
 * Groups item indices by a stable key in order of first appearance, while preserving
 * the original relative order of items within each group.
 *
 * Used by Dialogue executors to run turns sharing the same local TTS engine consecutively
 * (avoiding repeated VRAM model unloads/reloads) while still writing outputs back to
 * each turn's original dialogue index.
 */
export function groupIndicesByKey<T>(
  items: readonly T[],
  keyOf: (item: T, index: number) => string
): number[] {
  const buckets = new Map<string, number[]>();
  const keyOrder: string[] = [];

  for (let i = 0; i < items.length; i++) {
    const key = keyOf(items[i], i);
    let list = buckets.get(key);
    if (!list) {
      list = [];
      buckets.set(key, list);
      keyOrder.push(key);
    }
    list.push(i);
  }

  const ordered: number[] = [];
  for (const key of keyOrder) {
    const list = buckets.get(key);
    if (list) ordered.push(...list);
  }
  return ordered;
}
