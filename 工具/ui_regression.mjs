// 无需启动 WebView。用虚构数据检查两张页面的脚本、预检缓存和提示词。
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'

const config = {
  close_to_tray: true,
  default_output_dir: 'output',
  hard_limits: {
    schedule: { periods_per_day: 8 }, consecutive: {}, classes: {}, fixed_classes: [],
    solver: { workers: 4, fast_mode: true, num_plans: 3, max_time_seconds: 60 },
  },
}
let revision = 1, checked = 0, scheduled = 0, valid = true
let picked = 'demo.xlsx', slowResolve, slowStart
const started = new Promise(resolve => { slowStart = resolve })
const success = {
  valid: true, errors: [], warnings: [],
  stats: {
    teachers: 2, classes: 2, subjects: 1, teacher_ids: ['T01'], class_ids: ['C01'],
    example_subject: '语文', teacher_map: { '示例甲': 'T01', '示例乙': 'T02' },
    class_map: { '演示一班': 'C01', '演示二班': 'C02' }, ambiguous_names: ['重名示例'],
  },
}
async function invoke(name, args) {
  switch (name) {
    case 'get_config': return structuredClone(config)
    case 'set_config': Object.assign(config, args.config); return
    case 'get_file_info': return { exists: true, modified_ts: revision, size_bytes: 50 }
    case 'pick_input_file': return picked
    case 'validate_input':
      checked++
      if (args.path === 'slow.xlsx') {
        slowStart()
        return new Promise(resolve => { slowResolve = resolve })
      }
      return valid ? success : { valid: false, errors: ['invalid'], warnings: [], stats: {} }
    case 'get_progress': return null
    case 'run_scheduler': scheduled++; return { code: 0, message: 'ok', plans: [] }
    default: throw Error('unexpected command ' + name)
  }
}
const noop = () => {}
async function page(file) {
  const html = readFileSync(new URL('../ui/' + file, import.meta.url), 'utf8')
  const elements = Object.fromEntries([...html.matchAll(/ id="([^"]+)"/g)].map(([, id]) => [id, {
    style: {}, value: '', classList: { add: noop, remove: noop, toggle: noop, contains: () => false },
    querySelectorAll: () => [], addEventListener(evt, handler) { this[evt] = handler },
  }]))
  const get = id => { assert.ok(elements[id], 'missing id ' + id); return elements[id] }
  const document = { getElementById: get, addEventListener: noop, querySelectorAll: () => [],
    querySelector: selector => selector === 'input:invalid' ? null : { value: 'tray' } }
  const window = { __TAURI__: { core: { invoke } }, addEventListener: noop }
  const localStorage = { getItem: key => { assert.equal(key, 'paike_tutorial_seen'); return '1' } }
  const js = html.match(/<script>([\s\S]+?)<\/script>/)[1]
  runInNewContext(js, { document, window, localStorage, setInterval: noop, clearInterval: noop }, { filename: file })
  await new Promise(resolve => setImmediate(resolve))
  return get
}

const main = await page('index.html')
await main('btn-pick-file').onclick()
await main('btn-run').onclick()
assert.equal(checked, 1)
assert.equal(scheduled, 1)
revision++
valid = false
await main('btn-run').onclick()
assert.equal(checked, 2)
assert.equal(scheduled, 1)
valid = true
const input = main('requirements')
input.value = '示例甲教演示一班语文'
input.input()
await main('btn-gen-prompt').onclick()
const prompt = main('ai-prompt')
assert.match(prompt.value, /T01教C01语文/)
assert.doesNotMatch(prompt.value, /示例甲|示例乙|演示一班|演示二班|T02|C02/)
input.value = '重名示例'
input.input()
assert.equal(prompt.value, '')
await main('btn-gen-prompt').onclick()
assert.equal(prompt.value, '')
picked = 'slow.xlsx'
const slow = main('btn-pick-file').onclick()
await started
picked = 'new.xlsx'
await main('btn-pick-file').onclick()
slowResolve({ valid: false, errors: ['stale'] })
await slow
assert.doesNotMatch(main('validation-result').innerHTML, /stale/)
const settings = await page('settings.html')
settings('solver-mode').value = 'joint'
settings('solver-workers').value = '2'
await settings('solver-workers').onchange()
assert.equal(config.hard_limits.solver.workers, 2)
assert.equal(config.hard_limits.solver.fast_mode, false)
const before = checked
await main('btn-run').onclick()
assert.equal(checked, before + 1)
assert.equal(scheduled, 2)
console.log('UI regression passed')
