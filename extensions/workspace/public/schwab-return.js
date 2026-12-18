(() => {
  const query = new URLSearchParams(location.search)
  history.replaceState(null, '', location.pathname)
  const state = query.get('state')
  const back = () => location.replace('/#/broker-accounts?provider=schwab')
  if (!state || query.getAll('state').length !== 1 || !('BroadcastChannel' in window)) return back()
  const channel = new BroadcastChannel('qd-schwab-' + state)
  const timer = setTimeout(back, 3500)
  channel.onmessage = event => {
    if (event.data !== 'received') return
    clearTimeout(timer)
    channel.close()
    window.close()
    setTimeout(back, 300)
  }
  channel.postMessage({
    state,
    code: query.getAll('code').length === 1 ? query.get('code') : '',
    denied: query.has('error')
  })
})()
