/**
 * Optional Playwright E2E smoke test:
 * Verifies strict CSP (0 securitypolicyviolation), 0 console/page errors,
 * three-state theme sync, #settings-ranking deep link, and 0 horizontal overflow
 * across 4 viewports (1440 / 860 / 859 / 390), including 860px node table fit.
 *
 * Usage:
 *   E2E_URL=http://127.0.0.1:18765 [PLAYWRIGHT_MODULE=playwright] [EDGE_PATH=...] node tests/e2e-csp.mjs
 */
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { checkNodeOperations } from './node-operations.mjs'

const require = createRequire(import.meta.url)

function loadPlaywright() {
  const candidates = [process.env.PLAYWRIGHT_MODULE, 'playwright', 'playwright-core'].filter(Boolean)
  for (const mod of candidates) {
    try {
      return require(mod)
    } catch {
      // try next candidate
    }
  }
  throw new Error('Playwright module not found. Set PLAYWRIGHT_MODULE or install playwright.')
}

const BASE_URL = (process.env.E2E_URL || 'http://127.0.0.1:18765').replace(/\/$/, '')
const EDGE_PATH = process.env.EDGE_PATH || 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe'

async function main() {
  const { chromium } = loadPlaywright()
  const report = {
    baseUrl: BASE_URL,
    csp: '',
    cspViolations: [],
    consoleErrors: [],
    pageErrors: [],
    failedRequests: [],
    viewports: {},
    themeChecks: [],
    deepLinkChecked: false,
  }

  // Verify strict CSP headers on root response
  const rootResp = await fetch(BASE_URL + '/')
  assert.equal(rootResp.status, 200, 'root page must return 200')
  report.csp = rootResp.headers.get('content-security-policy') || ''
  assert.match(report.csp, /style-src 'self'/, 'CSP must enforce style-src self')
  assert.equal(rootResp.headers.get('x-frame-options'), 'DENY')

  // Seed 30 synthetic CDN nodes so pagination & 860px table layout are exercised
  const seedLines = Array.from({ length: 30 }, (_, i) => `192.0.2.${i + 1}:443#Node-${String(i + 1).padStart(2, '0')}`).join('\n')
  const importResp = await fetch(BASE_URL + '/api/import', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ kind: 'cdn', content: seedLines, tags: ['e2e-seed'] }),
  })
  assert.equal(importResp.status, 200, 'synthetic node seed import must succeed')

  const browser = await chromium.launch({
    executablePath: EDGE_PATH,
    headless: true,
    args: ['--no-sandbox', '--disable-gpu'],
  })

  try {
    const context = await browser.newContext({ viewport: { width: 1440, height: 900 }, colorScheme: 'light' })
    const page = await context.newPage()

    await page.exposeFunction('recordCspViolation', event => report.cspViolations.push(event))
    await page.addInitScript(() => {
      document.addEventListener('securitypolicyviolation', e => {
        window.recordCspViolation({
          directive: e.violatedDirective,
          effectiveDirective: e.effectiveDirective,
          blockedURI: e.blockedURI,
          sourceFile: e.sourceFile,
          lineNumber: e.lineNumber,
        })
      })
    })

    page.on('console', msg => {
      if (msg.type() === 'error') report.consoleErrors.push(msg.text())
    })
    page.on('pageerror', err => {
      report.pageErrors.push(err.message)
    })
    page.on('response', res => {
      if (res.status() >= 400 && !res.url().includes('/api/nodes/999999')) {
        report.failedRequests.push({ url: res.url(), status: res.status() })
      }
    })

    const hashes = ['#overview', '#nodes', '#tasks', '#sources', '#schedules', '#settings']
    const viewports = [
      { name: 'desktop-1440', width: 1440, height: 900 },
      { name: 'narrow-desktop-860', width: 860, height: 900 },
      { name: 'mobile-edge-859', width: 859, height: 900 },
      { name: 'mobile-390', width: 390, height: 844 },
    ]

    for (const vp of viewports) {
      await page.setViewportSize({ width: vp.width, height: vp.height })
      report.viewports[vp.name] = {}
      for (const hash of hashes) {
        await page.goto(BASE_URL + '/' + hash, { waitUntil: 'networkidle' })
        await page.locator('main section.panel:not(.empty-state)').first().waitFor()
        await page.waitForTimeout(180)
        const metrics = await page.evaluate(() => {
          const docOverflow = document.documentElement.scrollWidth - window.innerWidth
          const tableWrap = document.querySelector('.node-panel .table-wrap')
          const tableOverflow = tableWrap ? tableWrap.scrollWidth - tableWrap.clientWidth : 0
          const desktopVisible = !!document.querySelector('.sidebar') && getComputedStyle(document.querySelector('.sidebar')).display !== 'none'
          const mobileVisible = !!document.querySelector('.bottom-nav') && getComputedStyle(document.querySelector('.bottom-nav')).display !== 'none'
          return {
            docOverflow,
            tableOverflow,
            tableClientWidth: tableWrap ? tableWrap.clientWidth : null,
            tableScrollWidth: tableWrap ? tableWrap.scrollWidth : null,
            desktopVisible,
            mobileVisible,
          }
        })
        report.viewports[vp.name][hash] = metrics
        assert.ok(metrics.docOverflow <= 0, `${vp.name} ${hash}: page horizontal overflow ${metrics.docOverflow}px`)
        if (vp.width >= 860 && hash === '#nodes') {
          assert.ok(
            metrics.tableOverflow <= 0,
            `${vp.name} ${hash}: node table overflow ${metrics.tableOverflow}px (client=${metrics.tableClientWidth}, scroll=${metrics.tableScrollWidth})`,
          )
        }
        assert.notEqual(metrics.desktopVisible, metrics.mobileVisible, `${vp.name} ${hash}: desktop/mobile nav mutual exclusion broken`)
      }
    }

    // Verify #settings-ranking deep link works even when already on #settings
    await page.setViewportSize({ width: 1440, height: 900 })
    await page.goto(BASE_URL + '/#settings', { waitUntil: 'networkidle' })
    await page.waitForTimeout(150)
    await page.evaluate(() => { location.hash = '#settings-ranking' })
    await page.waitForTimeout(150)
    const rankingSelected = await page.evaluate(() => {
      const btn = Array.from(document.querySelectorAll('.settings-tabs [role="tab"]')).find(el => el.textContent?.includes('评分与更新'))
      return btn?.getAttribute('aria-selected')
    })
    assert.equal(rankingSelected, 'true', '#settings-ranking deep link must activate ranking tab when already on #settings')
    report.deepLinkChecked = true

    // Verify three-state theme switching
    for (const scheme of ['light', 'dark']) {
      await page.emulateMedia({ colorScheme: scheme })
      for (const [label, expectedTheme] of [
        ['浅色', 'light'],
        ['深色', 'dark'],
        ['自动', scheme],
      ]) {
        const btn = page.locator('.theme-switcher button', { hasText: label })
        await btn.click()
        await page.waitForTimeout(80)
        const state = await page.evaluate(() => ({
          theme: document.documentElement.dataset.theme,
          mode: document.documentElement.dataset.themeMode,
          switching: 'themeSwitching' in document.documentElement.dataset,
        }))
        assert.equal(state.theme, expectedTheme, `theme mismatch for ${scheme}/${label}`)
        assert.equal(state.switching, false, 'data-theme-switching attribute must not linger')
        report.themeChecks.push({ scheme, label, ...state })
      }
    }

    report.operations = await checkNodeOperations(page, BASE_URL)
  } finally {
    await browser.close()
  }

  assert.equal(report.cspViolations.length, 0, 'CSP violations detected: ' + JSON.stringify(report.cspViolations))
  assert.equal(report.consoleErrors.length, 0, 'Console errors detected: ' + JSON.stringify(report.consoleErrors))
  assert.equal(report.pageErrors.length, 0, 'Page errors detected: ' + JSON.stringify(report.pageErrors))
  assert.equal(report.failedRequests.length, 0, 'Failed HTTP requests detected: ' + JSON.stringify(report.failedRequests))

  console.log(JSON.stringify(report, null, 2))
}

main().catch(err => {
  console.error(err)
  process.exit(1)
})
