// 检查 practice_materials.html 指定行区间的真实行尾与空白字符（排查 SearchReplace 匹配失败）
const fs = require('fs');
const p = 'e:/LLM/LectureLearnLoop/server/templates/pages/practice_materials.html';
const buf = fs.readFileSync(p);
const t = buf.toString('utf8');
const crlf = (t.match(/\r\n/g) || []).length;
const lfOnly = (t.match(/(?<!\r)\n/g) || []).length;
console.log('CRLF=' + crlf + ' bareLF=' + lfOnly);
// 打印 3424 行码点明细
const lines = t.split(/\r\n|\n/);
for (const idx of [3423, 3432, 3444]) {
  const l = lines[idx];
  console.log((idx + 1) + ': ' + JSON.stringify(l));
  console.log('   codes: ' + Array.from(l).map(c => c.charCodeAt(0).toString(16)).join(' '));
}
