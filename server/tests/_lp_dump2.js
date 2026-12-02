// 按关键字定位并导出磁盘真实文本（供构造 SearchReplace 的 original_text）
const fs = require('fs');
const t = fs.readFileSync('e:/LLM/LectureLearnLoop/server/templates/pages/practice_materials.html', 'utf8');
const lines = t.split(/\r\n|\n/);
function dump(marker, before, after, file) {
  let idx = -1, count = 0;
  for (let i = 0; i < lines.length; i++) {
    if (lines[i].includes(marker)) { count++; if (count === 1) idx = i; }
  }
  if (idx < 0) { console.log('NOT FOUND: ' + marker); return; }
  const out = [];
  for (let i = Math.max(0, idx - before); i < Math.min(lines.length, idx + after); i++) {
    out.push((i + 1) + '|' + lines[i]);
  }
  fs.writeFileSync(file, out.join('\n'), 'utf8');
  console.log(marker + ' -> line ' + (idx + 1) + ' (matches=' + count + '), dumped ' + out.length + ' lines to ' + file);
}
dump('const isGoal = n.type', 4, 46, 'e:/LLM/LectureLearnLoop/server/tests/_lp_ds_tree.txt');
dump('找到该stage的所有子知识点', 1, 82, 'e:/LLM/LectureLearnLoop/server/tests/_lp_ds_hl.txt');
dump('恢复所有节点的正常显示', 1, 52, 'e:/LLM/LectureLearnLoop/server/tests/_lp_ds_rs.txt');
