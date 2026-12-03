/**
 * Keeps only the newest of overlapping requests: each call gets a token, and a result is applied only if no newer
 * call started meanwhile. Used where filters can change faster than the server answers.
 */
export function latestOnly() {
  let current = 0;
  return {
    async run<T>(work: () => Promise<T>): Promise<{ stale: boolean; value?: T; error?: unknown }> {
      current += 1;
      const token = current;
      try {
        const value = await work();
        return token === current ? { stale: false, value } : { stale: true };
      } catch (error) {
        return token === current ? { stale: false, error } : { stale: true };
      }
    },
  };
}
