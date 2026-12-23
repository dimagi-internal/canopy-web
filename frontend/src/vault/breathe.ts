/** Checking who may read a connection is hundreds of small WebCrypto calls in a row. Awaiting each one never gives
 *  the browser a turn to draw or take a click, so the page looks frozen until the last. A long loop awaits its own
 *  `breather()` between items: it hands the page a turn once `every` ms have passed, and costs nothing before that. */
export function breather(every = 12): () => Promise<void> {
  let last = performance.now()
  return async () => {
    if (performance.now() - last < every) return
    await nextTurn()
    last = performance.now()
  }
}

/** A message, not `setTimeout`: a hidden tab slows timers to one a second, which would stall a share left running. */
function nextTurn(): Promise<void> {
  return new Promise((resolve) => {
    const { port1, port2 } = new MessageChannel()
    port1.onmessage = () => {
      port1.close()
      resolve()
    }
    port2.postMessage(null)
  })
}
