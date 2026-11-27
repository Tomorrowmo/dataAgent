// 导出首页示例：把 web/lib/homeExamples.ts + recipes.ts 转成 JS，写出网页端上传的
// 样例 CSV、示例问题和卡片上的预期数值。用法：node tools/home_examples_dump.cjs web tmp/home_examples
// 注意：示例·参数优化DOE 等少数数据由后端注册时预置（services/seed_content.py），以后端为准。
const fs = require('fs');
const path = require('path');
const ts = require(path.resolve(process.argv[2], 'node_modules/typescript'));
const web = path.resolve(process.argv[2]);
const out = path.resolve(process.argv[3]);
fs.mkdirSync(out, { recursive: true });
for (const f of ['homeExamples', 'recipes']) {
  const src = fs.readFileSync(path.join(web, 'lib', f + '.ts'), 'utf8');
  const js = ts.transpileModule(src, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } }).outputText;
  fs.writeFileSync(path.join(out, f + '.js'), js);
}
const ex = require(path.join(out, 'homeExamples.js'));
const rc = require(path.join(out, 'recipes.js'));
const samples = {};
for (const [name, make] of Object.entries(ex.SAMPLES)) samples[name] = make();
for (const s of rc.STARTERS) samples[s.datasetName] = s.makeCsv();
fs.mkdirSync(path.join(out, 'csv'), { recursive: true });
for (const [name, text] of Object.entries(samples)) fs.writeFileSync(path.join(out, 'csv', name + '.csv'), text);
const qs = [];
for (const tab of ex.DEFAULT_EXAMPLES.tabs) for (const q of tab.questions) {
  const b = ex.BUILTIN_RESULTS[q.builtin_key] || {};
  qs.push({ id: q.id, tab: tab.name, text: q.text, samples: q.samples, kpis: b.kpis, chain: b.chain });
}
fs.writeFileSync(path.join(out, 'questions.json'), JSON.stringify(qs, null, 1));
console.log(Object.keys(samples).length, 'samples,', qs.length, 'questions');
