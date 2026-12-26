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
let revision = 1, checked = 0, scheduled = 0, valid = true, lastText, runText
let picked = 'demo.xlsx', slowResolve, slowStart
let chooseFolder, runDirectory, openedPath, outputFiles = {}
const started = new Promise(resolve => { slowStart = resolve })
const success = {
  valid: true, errors: [], warnings: [],
  stats: {
    teachers: 2, classes: 2, subjects: 1, teacher_ids: ['T01'], class_ids: ['C01'],
    example_subject: '语文', teacher_map: { '示例甲': 'T01', '示例乙': 'T02' },
    teacher_options: [['T01','示例甲','语文'],['T02','示例乙','语文']],
    class_options: [['C01','演示一班',['语文']],['C02','演示二班',['语文']]],
    class_map: { '演示一班': 'C01', '演示二班': 'C02' }, ambiguous_names: ['重名示例'],
  },
}
async function invoke(name, args) {
  switch (name) {
    case 'get_config': return structuredClone(config)
    case 'set_config': Object.assign(config, args.config); return
    case 'get_file_info': return { exists: true, modified_ts: revision, size_bytes: 50 }
    case 'pick_input_file': return picked
    case 'pick_output_dir': return chooseFolder()
    case 'open_path': openedPath = args.path; return
    case 'validate_input':
      lastText = args.requirements
      checked++
      if (args.path === 'slow.xlsx') {
        slowStart()
        return new Promise(resolve => { slowResolve = resolve })
      }
      return valid ? success : { valid: false, errors: ['invalid'], warnings: [], stats: {} }
    case 'get_progress': return null
    case 'run_scheduler':
      runText = args.requirements
      runDirectory = args.outputDir
      scheduled++
      return { code: 0, message: 'ok', plans: [], ...outputFiles }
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
    createElement: () => ({querySelector: () => ({})}),
    querySelector: selector => selector === 'input:invalid' ? null : { value: 'tray' } }
  const window = { __TAURI__: { core: { invoke } }, addEventListener(event, handler) {
    if (event === 'focus') get.focus = handler
  } }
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
function choose(field, value) {
  const el = main('rule-' + field)
  el.value = value
  el.onchange()
}
choose('type', 'teacher_unavailable')
choose('teacher', 'T02')
choose('day', '3')
choose('period', 'pm')
await main('btn-run').onclick()
assert.equal(scheduled, 2)
main('rule-add').onclick()
assert.match(main('rule-list').innerHTML, /周三第6–8节/)
choose('type', 'class_fixed_subject')
choose('class', 'C01')
choose('subject', '语文')
choose('day', '1')
choose('period', '3')
main('rule-add').onclick()
await main('btn-check').onclick()
const rules = JSON.parse(lastText).constraints
assert.deepEqual(rules[0], { type:'teacher_unavailable',teacher:'T02',days:[3],periods:[6,7,8] })
assert.deepEqual(rules[1], { type:'class_fixed_subject',class:'C01',subject:'语文',day:1,period:3 })
assert.doesNotMatch(lastText, /示例|演示/)
input.value = '示例甲周三没空'
input.input()
success.stats.requirement_check = {total:3,ok:2,bad:1,notes:['未识别<示例>'],understood:['1','2']}
await main('btn-gen-prompt').onclick()
assert.doesNotMatch(prompt.value, /T02|示例甲/)
await main('btn-run').onclick()
assert.equal(scheduled, 2)
assert.match(main('req-review').innerHTML,/&lt;示例&gt;/)
main('req-accept').checked = true
await main('btn-run').onclick()
assert.equal(scheduled, 3)
assert.equal(lastText,runText)
main('rule-list').onclick({target:{dataset:{remove:'0'}}})
assert.equal(main('req-accept').checked, false)
await main('btn-check').onclick()
assert.doesNotMatch(lastText,/teacher_unavailable/)
success.stats.requirement_check = {total:1, ok:1, bad:0, notes:[], understood:['1']}
success.stats.walk_review = ['C02 接收<C01> 10人，合计50人上课']
success.stats.walk_issues = ['走班课时核对']
revision++
await main('btn-run').onclick()
assert.equal(scheduled, 3)
assert.equal(main('walk-accept-box').hidden, false)
assert.match(main('status').textContent, /第①步核对走班/)
assert.match(main('validation-result').innerHTML, /接收&lt;C01&gt; 10人，合计50人上课/)
main('walk-accept').checked = true
main('walk-accept').onchange()
assert.match(main('status').textContent, /可以开始排课/)
await main('btn-run').onclick()
assert.equal(scheduled, 4)
revision++
await main('btn-run').onclick()
assert.equal(scheduled, 4)
assert.equal(main('walk-accept').checked, false)

// Windows 文件夹对话框关闭时，异步的 focus 回调也在读取上一次保存的位置。
for (const view of [settings, main]) {
  const expected = view === settings ? 'E:\\settings' : 'E:\\chosen'
  chooseFolder = () => {
    queueMicrotask(() => view.focus())
    return expected
  }
  await view('btn-pick-dir').onclick()
  await view.focus()
  assert.equal(config.default_output_dir, expected)
  assert.equal(view('dir-name').textContent, expected)
}
success.stats.walk_issues = []
revision++
const cards = []
main('result-cards').appendChild = card => cards.push(card)
outputFiles = {output_xlsx:'E:\\chosen\\result.xlsx', output_pdf:'C:\\recovered\\result.pdf'}
await main('btn-run').onclick()
assert.equal(runDirectory, 'E:\\chosen')
chooseFolder = () => 'E:\\later'
await main('btn-pick-dir').onclick()
const buttons = cards.filter(c => c.className.includes('open-dir-btn'))
assert.equal(buttons.length, 2)
await buttons[0].onclick()
assert.equal(openedPath, 'E:\\chosen\\')
await buttons[1].onclick()
assert.equal(openedPath, 'C:\\recovered\\')
console.log('UI regression passed')
