import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
const source = readFileSync(new URL('../web/openPython.js', import.meta.url))
const { savePython, createSignal } = await import('data:text/javascript;base64,' + source.toString('base64'))
const ok = data => ({ code: 1, data })
test('refuse a disabled runtime or missing handler before saving', async () => {
  for (const reply of [{ code: 0 }, ok({ runtimeMode: 'open_python', manifest: { handlers: ['initialize'] } })]) {
    let writes = 0
    await assert.rejects(savePython('pass', 'demo', () => reply, () => { writes++ }))
    assert.equal(writes, 0)
  }
})
test('save the inspected preview and create only a signal deployment', async () => {
  let checked
  const id = await savePython('def run(ctx): pass', 'demo', body => {
    checked = body
    return ok({ runtimeMode: 'open_python', manifest: { handlers: ['run'] } })
  }, body => {
    assert.deepEqual(body, checked)
    assert.equal(body.code, 'def run(ctx): pass')
    return ok({ id: 9 })
  })
  await assert.rejects(createSignal(id, 'demo', 0, assert.fail), /invalidSignal/)
  assert.equal(await createSignal(id, 'demo', 10000, body => {
    assert.equal(body.executionMode, 'signal')
    assert.equal(body.sourceId, 9)
    assert.equal(body.credentialId, undefined)
    assert.equal(body.openPython.max_restarts, 0)
    return ok({ id: 42 })
  }), 42)
})
