export async function savePython (code, name, compile, save) {
  const payload = { code, name, runtimeMode: 'open_python', metadata: { markets: ['USStock'], timeframe: '1s' } }
  const result = await compile(payload)
  const { runtimeMode, manifest } = result.data || {}
  if (result.code !== 1 || runtimeMode !== 'open_python' || !manifest ||
    !Array.isArray(manifest.handlers) || !manifest.handlers.some(h => ['main', 'run', 'on_tick'].includes(h))) {
    throw new Error(result.code === 1 ? 'entryRequired' : result.msg)
  }
  return savedId(await save(payload))
}

export async function createSignal (sourceId, name, initialCapital, create) {
  if (!Number.isSafeInteger(sourceId) || sourceId <= 0 || !Number.isFinite(initialCapital) || initialCapital <= 0) {
    throw new Error('invalidSignal')
  }
  return savedId(await create({
    sourceId,
    name,
    initialCapital,
    runtimeMode: 'open_python',
    executionMode: 'signal',
    openPython: { max_restarts: 0, stop_grace_seconds: 20 }
  }))
}

function savedId ({ code, data, msg }) {
  if (code !== 1 || !data || !Number.isSafeInteger(data.id) || data.id <= 0) throw new Error(msg || 'failed')
  return data.id
}
