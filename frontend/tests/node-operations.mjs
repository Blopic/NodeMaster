import assert from 'node:assert/strict'

/** Exercise only the synthetic nodes seeded by the local E2E runner. */
export async function checkNodeOperations(page, baseUrl) {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto(baseUrl + '/#overview', { waitUntil: 'networkidle' })
  await page.locator('.recommendation-panel').waitFor()
  const button = name => page.getByRole('button', { name, exact: true })
  const modal = page.locator('dialog[open]')
  const openNodes = async () => {
    await page.evaluate(() => { location.hash = '#nodes' })
    await page.locator('.node-panel tbody button.text-button').first().waitFor()
  }
  let downloads = 0
  page.on('download', () => { downloads++ })
  await page.evaluate(() => {
    window.testCopies = []
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: async text => window.testCopies.push(text) } })
    const original = window.fetch.bind(window)
    // Resolve after cancellation even if the browser would normally drop the response.
    window.delayedExports = []
    window.fetch = (input, options) => {
      if (input !== '/api/export') return original(input, options)
      return new Promise(resolve => {
        window.delayedExports.push({ signal: options.signal, finish: () => resolve(new Response('late')) })
      })
    }
    window.restoreFetch = () => { window.fetch = original }
  })
  await openNodes()
  for (const [index, close] of ['button', 'escape', 'navigate'].entries()) {
    const copy = close !== 'escape'
    await button(copy ? '批量复制' : '批量导出').click()
    await modal.locator('form').evaluate(form => { form.requestSubmit(); form.requestSubmit() })
    await button('处理中…').waitFor()
    assert.equal(await page.evaluate(() => window.delayedExports.length), index + 1)
    if (close === 'button') await button('取消').click()
    if (close === 'escape') await page.keyboard.press('Escape')
    if (close === 'navigate') await page.evaluate(() => { location.hash = '#tasks' })
    await modal.waitFor({ state: 'detached' })
    assert.equal(await page.evaluate(async () => {
      const last = window.delayedExports.at(-1)
      last.finish()
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
      return last.signal?.aborted
    }), true)
  }
  await page.evaluate(() => window.restoreFetch())
  assert.equal(await page.evaluate(() => window.testCopies.length), 0)
  assert.equal(downloads, 0)

  await openNodes()
  await page.locator('.node-panel tbody button.text-button').first().click()
  await button('编辑节点').click()
  const notes = page.locator('dialog.dialog-wide').getByLabel('备注')
  await notes.fill('回退时保留草稿')
  for (const cancel of ['escape', 'button']) {
    await page.goBack()
    await button('继续编辑').waitFor()
    if (cancel === 'escape') await page.keyboard.press('Escape')
    else await button('继续编辑').click()
    await button('继续编辑').waitFor({ state: 'detached' })
    assert.equal(await notes.inputValue(), '回退时保留草稿')
    assert.equal(new URL(page.url()).hash, '#nodes')
  }
  await page.goBack()
  await button('放弃修改').click()
  await page.waitForURL('**/#tasks')
  await modal.waitFor({ state: 'detached' })

  await page.setViewportSize({ width: 390, height: 844 })
  await page.evaluate(() => {
    location.hash = '#nodes'
    window.testSaves = []
    window.AndroidBridge = {
      saveTextFileWithResult(id) { window.testSaves.push(id) },
      copyText() { return false },
    }
  })
  await button('批量导出').click()
  const answer = (index, status) => page.evaluate(([i, result]) => {
    const detail = { id: window.testSaves[i], status: result }
    return !window.dispatchEvent(new CustomEvent('nodemaster-save-result', { cancelable: true, detail }))
  }, [index, status])
  for (const [index, status] of ['cancelled', 'failed', 'saved'].entries()) {
    await button('下载文件').click()
    await page.waitForFunction(i => window.testSaves.length === i + 1, index)
    assert.equal(await button('取消').isDisabled(), true)
    if (index) assert.equal(await answer(index - 1, 'saved'), false)
    assert.equal(await answer(index, status), true)
    if (status === 'cancelled') await modal.getByText(/已取消保存/).waitFor()
    if (status === 'failed') await modal.getByRole('alert').waitFor()
  }
  await modal.waitFor({ state: 'detached' })
  await page.getByText('文件已保存。', { exact: true }).waitFor()
  await button('批量复制').click()
  await button('复制到剪贴板').click()
  await modal.getByRole('alert').waitFor()
  await button('取消').click()
  assert.equal(downloads, 0)
  return { cancellations: 3, duplicateSubmissions: 0, draftPreserved: true, nativeCallbacks: 3, downloads }
}
