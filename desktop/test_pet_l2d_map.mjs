/**
 * pet_l2d_map.mjs 纯函数断言（node --test 或直跑）：
 *   node desktop/test_pet_l2d_map.mjs
 * 覆盖：表情名模糊匹配（A 轨）/ exp3 解析三种 blend / 参数兜底裁剪 / 值域钳制。
 */
import test from 'node:test';
import assert from 'node:assert';
import {
  EMOTIONS, normalizeName, matchExpressions,
  PARAM_FALLBACK, buildParamFallback, parseExp3, clampParam,
} from './pet_l2d_map.mjs';

test('normalizeName: 下划线/连字符转空格、去扩展名、小写', () => {
  assert.strictEqual(normalizeName('Smile_Big.exp3.json'), 'smile big');
  assert.strictEqual(normalizeName('F-01'), 'f 01');
  assert.strictEqual(normalizeName(null), '');
});

test('matchExpressions: 无意义名全不命中（F_01 类）', () => {
  const m = matchExpressions(['F_01', 'F_02', 'exp_a']);
  for (const e of EMOTIONS) assert.strictEqual(m[e], null, e);
});

test('matchExpressions: 日系/中文/英文别名各自命中', () => {
  assert.strictEqual(matchExpressions(['笑顔']).happy, '笑顔');
  assert.strictEqual(matchExpressions(['落ち込み']).sad, '落ち込み');
  assert.strictEqual(matchExpressions(['怒り']).angry, '怒り');
  assert.strictEqual(matchExpressions(['戸惑い']).surprised, '戸惑い');
  assert.strictEqual(matchExpressions(['眠り']).relaxed, '眠り');
  assert.strictEqual(matchExpressions(['开心就好']).happy, '开心就好');
  assert.strictEqual(matchExpressions(['Angry Face']).angry, 'Angry Face');
});

test('matchExpressions: 同情绪多候选取规范化后最短名（smile 胜 smile_big）', () => {
  const m = matchExpressions(['smile_big', 'smile']);
  assert.strictEqual(m.happy, 'smile');
});

test('matchExpressions: 一名一情绪互斥 + 每情绪独立返回', () => {
  const m = matchExpressions(['happy_sad', 'cry']);
  // 'happy_sad' 规范化含 happy 与 sad 两别名，按 EMOTIONS 顺序 happy 先认领
  assert.strictEqual(m.happy, 'happy_sad');
  assert.strictEqual(m.sad, 'cry'); // sad 只能拿剩下的
  const none = matchExpressions([]);
  assert.deepStrictEqual(EMOTIONS.map((e) => none[e]), [null, null, null, null, null]);
});

test('buildParamFallback: 只保留模型实存参数，缺的全剔', () => {
  const fb = buildParamFallback(['ParamMouthForm', 'ParamEyeLOpen']);
  assert.deepStrictEqual(Object.keys(fb.happy).sort(), ['ParamEyeLOpen', 'ParamMouthForm']);
  assert.strictEqual(fb.happy.ParamMouthForm, PARAM_FALLBACK.happy.ParamMouthForm);
  assert.deepStrictEqual(Object.keys(fb.relaxed), ['ParamEyeLOpen', 'ParamMouthForm']);
  const empty = buildParamFallback([]);
  for (const e of EMOTIONS) assert.deepStrictEqual(Object.keys(empty[e]), []);
  assert.doesNotThrow(() => buildParamFallback(null));
});

test('parseExp3: blend 缺省/非法归 Add，非数字条目剔除', () => {
  const ps = parseExp3({
    Parameters: [
      { Id: 'ParamA', Value: 0.5 },
      { Id: 'ParamB', Value: -1, Blend: 'Multiply' },
      { Id: 'ParamC', Value: 0.2, Blend: 'Bogus' },
      { Id: 'ParamD', Value: 'x' },
      null,
      { Id: 'ParamE', Value: 1, Blend: 'Overwrite' },
    ],
  });
  assert.deepStrictEqual(ps, [
    { id: 'ParamA', to: 0.5, blend: 'Add' },
    { id: 'ParamB', to: -1, blend: 'Multiply' },
    { id: 'ParamC', to: 0.2, blend: 'Add' },
    { id: 'ParamE', to: 1, blend: 'Overwrite' },
  ]);
  assert.deepStrictEqual(parseExp3(null), []);
});

test('clampParam: 已知参数钳值域，未知参数透传', () => {
  assert.strictEqual(clampParam('ParamEyeLOpen', 1.4), 1);
  assert.strictEqual(clampParam('ParamEyeLOpen', -0.2), 0);
  assert.strictEqual(clampParam('ParamMouthForm', -1.5), -1);
  assert.strictEqual(clampParam('ParamCustom', 99), 99);
});
