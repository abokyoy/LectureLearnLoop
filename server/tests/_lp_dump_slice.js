// 把 practice_materials.html 的 3400-3640 行原文切出来落盘（绕开 IDE 缓存，核对磁盘真实内容）
const fs = require('fs');
const t = fs.readFileSync('e:/LLM/LectureLearnLoop/server/templates/pages/practice_materials.html', 'utf8');
const lines = t.split(/\r\n|\n/);
const out = [];
for (let i = 3644; i < 3950 && i < lines.length; i++) {
  out.push((i + 1) + '|' + lines[i]);
}
fs.writeFileSync('e:/LLM/LectureLearnLoop/server/tests/_lp_disk_slice2.txt', out.join('\n'), 'utf8');
console.log('written', out.length, 'lines');
// 另外统计当前文件里几个关键标记是否存在（判断 n1 修复是否在盘上）
const marks = {
  'bugfix_edges_copy': t.includes("map(e => ({ ...e }))"),
  'bugfix_validEdges_out': /const validEdges = edges\.filter/.test(t),
  'simulation_force_fishbone': t.includes('创建鱼骨图布局的力导向图'),
  'old_layout_comment': t.includes('预设主线节点的固定位置'),
  'new_layout_comment': t.includes('线性鱼骨布局：与技能树同款卡片规格'),
};
console.log(JSON.stringify(marks));
