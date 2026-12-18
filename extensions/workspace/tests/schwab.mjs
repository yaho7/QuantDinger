import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
const source = readFileSync(new URL('../web/schwab.js', import.meta.url))
const { parseReturn, connected } = await import('data:text/javascript;base64,' + source.toString('base64'))
const pending = { callback_url: 'https://127.0.0.1', state: 'fresh' }
test('only the exact callback and current authorization can complete', () => {
  const url = 'https://127.0.0.1/?state=fresh&code=c%40b'
  assert.equal(parseReturn(url, pending).code, 'c@b')
  for (const bad of [url.replace('fresh', 'old'), url.replace('127.0.0.1', 'example.org'),
    url + '&state=fresh', url + '&code=b', url.replace('/?', '/bad?'), url.split('?')[0]]) {
    assert.throws(() => parseReturn(bad, pending))
  }
  assert.equal(parseReturn('https://127.0.0.1/?state=fresh&error=access_denied', pending).denied, true)
})
test('an expired refresh token cannot show a connected badge', () => {
  const oauth = { configured: true, has_refresh_token: true, refresh_expires_at: 1 }
  assert.equal(connected(oauth), false)
  assert.equal(connected({ ...oauth, refresh_expires_at: Date.now() / 1000 + 100 }), true)
})
