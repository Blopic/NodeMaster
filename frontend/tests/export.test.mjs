import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import ts from 'typescript'

const source = await readFile(new URL('../src/api.ts', import.meta.url), 'utf8')
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } })
const { copyText, fetchExport, downloadExport } = await import('data:text/javascript;base64,' + Buffer.from(outputText).toString('base64'))

function bridge(t, handlers) {
  const previous = globalThis.window
  const target = Object.assign(new EventTarget(), { AndroidBridge: handlers })
  globalThis.window = target
  t.after(() => { if (previous === undefined) delete globalThis.window; else globalThis.window = previous })
  return (id, status) => target.dispatchEvent(new CustomEvent('nodemaster-save-result', { cancelable: true, detail: { id, status } }))
}

test('export cancellation reaches fetch and remains distinguishable from a connection failure', async t => {
  const original = globalThis.fetch
  t.after(() => { globalThis.fetch = original })
  const request = new AbortController()
  globalThis.fetch = async (_path, options) => {
    assert.equal(options.signal, request.signal)
    options.signal.throwIfAborted()
  }
  request.abort()
  await assert.rejects(fetchExport({}, request.signal), { name: 'AbortError' })
})

test('aborting during body decoding prevents the native save call', async t => {
  let writes = 0
  bridge(t, { saveTextFile: () => writes++ })
  const request = new AbortController()
  const response = new Response('payload')
  response.text = async () => { request.abort(); return 'payload' }
  await assert.rejects(downloadExport(response, request.signal), { name: 'AbortError' })
  assert.equal(writes, 0)
})

test('a failed Android clipboard write never reports success', async t => {
  bridge(t, { copyText: () => false })
  await assert.rejects(copyText('example'), /剪贴板/)
})

test('save waits for the matching native result, handles cancel and supports retry', async t => {
  const events = []
  const answer = bridge(t, { saveTextFileWithResult: (id, name, text) => events.push({ id, name, text }) })
  const start = () => downloadExport(new Response('sample', { headers: { 'Content-Disposition': 'attachment; filename="test.csv"' } }))
  const first = start()
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(events[0].name, 'test.csv')
  assert.equal(events[0].text, 'sample')
  assert.equal(answer('unrelated', 'saved'), true)
  assert.equal(answer(events[0].id, 'cancelled'), false)
  assert.equal(await first, 'cancelled')
  const retry = start()
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(answer(events[0].id, 'saved'), true)
  assert.equal(answer(events[1].id, 'failed'), false)
  await assert.rejects(retry, /保存失败/)
  const last = start()
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(answer(events[2].id, 'saved'), false)
  assert.equal(await last, 'saved')
  assert.equal(answer(events[2].id, 'failed'), true)
})

test('legacy Android save only confirms submission', async t => {
  bridge(t, { saveTextFile: () => {} })
  assert.equal(await downloadExport(new Response('file')), 'requested')
})
