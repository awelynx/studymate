/**
 * Initial data the page reads once (state, decisions, chat history, config, probe options). Each task returns
 * whether it succeeded; run() starts the tasks that have not succeeded yet and are not in flight, so calling it
 * again when the event stream reconnects fills in whatever failed before.
 */
export function initialLoads(tasks: Record<string, () => Promise<boolean>>) {
  const done = new Set<string>();
  const running = new Set<string>();
  return {
    run(): Promise<void> {
      const started = Object.entries(tasks)
        .filter(([name]) => !done.has(name) && !running.has(name))
        .map(async ([name, task]) => {
          running.add(name);
          try {
            if (await task()) done.add(name);
          } catch {
            // The task reports its own error; it is retried on the next run().
          } finally {
            running.delete(name);
          }
        });
      return Promise.all(started).then(() => undefined);
    },
    pending: () => Object.keys(tasks).filter((name) => !done.has(name)),
  };
}
