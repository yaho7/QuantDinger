export const callbackPath = '/schwab-callback.html'

export function connected (oauth) {
  return !!(oauth && oauth.configured && oauth.has_refresh_token && !oauth.needs_reauth &&
    (!oauth.refresh_expires_at || oauth.refresh_expires_at * 1000 > Date.now()))
}

export async function api (vm, action, body) {
  const path = action === 'save' ? '/api/settings/save' : '/api/market/schwab/' + action
  const response = await fetch(path, {
    method: body ? 'POST' : 'GET',
    cache: 'no-store',
    headers: { Authorization: 'Bearer ' + vm.$store.getters.token, 'Content-Type': 'application/json' },
    body: body && JSON.stringify(body)
  })
  const result = await response.json()
  if (!response.ok || result.code !== 1) throw new Error(action)
  return result.data
}

export function parseReturn (value, pending) {
  const actual = new URL(value)
  const expected = new URL(pending.callback_url)
  const q = actual.searchParams
  if (actual.origin !== expected.origin || actual.pathname !== expected.pathname ||
      actual.username || actual.password || actual.hash || q.getAll('state').length !== 1 ||
      q.get('state') !== pending.state || q.getAll('code').length > 1) throw new Error('invalid')
  return { code: q.get('code'), denied: q.has('error'), state: q.get('state') }
}
