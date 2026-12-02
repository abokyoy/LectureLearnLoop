'use strict';
/**
 * 桌面宠物纯逻辑断言（node 直测，不依赖 electron）：
 *   node desktop/test_pet_logic.js
 * 覆盖：emotionToExpr 全分支 / 模型魔数 / id 消毒 / JSON 原子写读回落。
 */
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');
const os = require('os');

const pet = require('./pet_bridge');
const { emotionToExpr, modelKindOfHead, sanitizeId, safeWriteJsonSync, readJsonSafeSync,
  isMoc3Head, live2dEntryOk, dirSizeLimited, findModel3Json } = pet;

test('emotionToExpr: 标准词直接命中', () => {
  assert.deepStrictEqual(emotionToExpr('happy'), { name: 'happy', w: 1.0 });
  assert.deepStrictEqual(emotionToExpr('sad'), { name: 'sad', w: 1.0 });
  assert.deepStrictEqual(emotionToExpr('angry'), { name: 'angry', w: 1.0 });
  assert.deepStrictEqual(emotionToExpr('surprised'), { name: 'surprised', w: 1.0 });
  assert.deepStrictEqual(emotionToExpr('thinking'), { name: 'relaxed', w: 1.0 });
});

test('emotionToExpr: 大小写/前后空白无关', () => {
  assert.strictEqual(emotionToExpr('  HAPPY  ').name, 'happy');
  assert.strictEqual(emotionToExpr('Delighted').name, 'happy');
});

test('emotionToExpr: emoji 前缀剥离后命中（云端常见 😊happy）', () => {
  assert.strictEqual(emotionToExpr('\u{1F60A}happy').name, 'happy');
  assert.strictEqual(emotionToExpr('❤️ loving').name, 'happy');
});

test('emotionToExpr: 逗号/多值取首个命中', () => {
  assert.strictEqual(emotionToExpr('sad,angry').name, 'sad');
  assert.strictEqual(emotionToExpr('neutral,delighted').name, 'happy');
});

test('emotionToExpr: 尴尬/困惑系折成弱化 surprised(0.5)', () => {
  assert.deepStrictEqual(emotionToExpr('embarrassed'), { name: 'surprised', w: 0.5 });
  assert.deepStrictEqual(emotionToExpr('confused'), { name: 'surprised', w: 0.5 });
});

test('emotionToExpr: 未识别/空/非串一律回落 neutral，绝不抛错', () => {
  assert.deepStrictEqual(emotionToExpr('something_unknown'), { name: 'neutral', w: 0 });
  assert.strictEqual(emotionToExpr('').name, 'neutral');
  assert.strictEqual(emotionToExpr(null).name, 'neutral');
  assert.strictEqual(emotionToExpr(undefined).name, 'neutral');
  assert.strictEqual(emotionToExpr(123).name, 'neutral');
  assert.strictEqual(emotionToExpr({}).name, 'neutral');
});

test('modelKindOfHead: glb / zip / 其它', () => {
  assert.strictEqual(modelKindOfHead(0x67, 0x6c, 0x54, 0x46), 'glb');   // 'glTF'
  assert.strictEqual(modelKindOfHead(0x50, 0x4b, 0x03, 0x04), 'zip');   // PK..
  assert.strictEqual(modelKindOfHead(0x00, 0x01, 0x02, 0x03), null);
});

test('sanitizeId: 目录穿越与非法字符被清除', () => {
  const a = sanitizeId('../../etc/passwd');
  assert.ok(!a.includes('/') && !a.includes('\\') && !a.includes('..'), a);
  const b = sanitizeId('..\\..\\x');
  assert.ok(!b.includes('\\') && !b.includes('..'), b);
  assert.strictEqual(sanitizeId('正常名字.vrm'), '____.vrm'); // 非 ASCII 逐字替换不产生穿越面
  assert.strictEqual(sanitizeId('pet_default.vrm'), 'pet_default.vrm'); // 合法 id 往返不变
  assert.strictEqual(sanitizeId(''), 'model');
  const c = sanitizeId('...');
  assert.ok(!c.includes('.'), c);
});

test('safeWriteJsonSync + readJsonSafeSync 往返', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'petlogic-'));
  const f = path.join(dir, 'cfg.json');
  safeWriteJsonSync(f, { active: 'a.vrm', enabled: true });
  assert.deepStrictEqual(readJsonSafeSync(f, {}), { active: 'a.vrm', enabled: true });
  // 半截 JSON 回落默认，不抛
  fs.writeFileSync(f, '{ broken');
  assert.deepStrictEqual(readJsonSafeSync(f, { fallback: 1 }), { fallback: 1 });
  // 不存在回落默认
  assert.deepStrictEqual(readJsonSafeSync(path.join(dir, 'nope.json'), { d: 2 }), { d: 2 });
  fs.rmSync(dir, { recursive: true, force: true });
});

test('pet_default.vrm 内置形象存在且魔数为 glb/zip', () => {
  const f = path.join(__dirname, 'pet_assets', 'pet_default.vrm');
  assert.ok(fs.existsSync(f), 'pet_assets/pet_default.vrm 应存在');
  const b = fs.readFileSync(f).subarray(0, 4);
  const kind = modelKindOfHead(b[0], b[1], b[2], b[3]);
  assert.ok(kind === 'glb' || kind === 'zip', '内置形象容器应为 glb 或 zip，实际 ' + kind);
});

/* ---------------- Live2D 纯函数（魔数按官方规范独立取值，不照实现反推） ---------------- */

test('isMoc3Head: 规范魔数 \'MOC3\' = 4D 4F 43 33', () => {
  const magic = [...Buffer.from('MOC3', 'ascii')]; // 来自 Live2D 官方规范，非实现抄录
  assert.strictEqual(magic[0], 0x4d); assert.strictEqual(magic[3], 0x33);
  assert.strictEqual(isMoc3Head(...magic), true);
  assert.strictEqual(isMoc3Head(0x50, 0x4b, 0x03, 0x04), false); // zip 头
  assert.strictEqual(isMoc3Head(0x4d, 0x4f, 0x43, 0x32), false); // 假想 MOC2
  assert.strictEqual(isMoc3Head(undefined, undefined, undefined, undefined), false);
});

test('live2dEntryOk: 五类拒绝 + 一条通过', () => {
  const okMoc = { FileReferences: { Moc: 'model.moc3' } };
  const has = (r) => r === 'model.moc3';
  const headOK = () => [...Buffer.from('MOC3')];
  assert.strictEqual(live2dEntryOk(okMoc, has, headOK), '');
  assert.ok(live2dEntryOk({}, has, headOK).includes('Moc'));                      // 缺 Moc
  assert.ok(live2dEntryOk({ FileReferences: { Moc: 'a.txt' } }, has, headOK).length > 0); // 非 .moc3
  assert.ok(live2dEntryOk({ FileReferences: { Moc: 'x.moc3' } }, () => false, headOK).includes('不存在'));
  assert.ok(live2dEntryOk(okMoc, has, () => [1, 2, 3, 4]).includes('魔数'));
  assert.ok(live2dEntryOk(null, has, headOK).length > 0);   // 空 settings 不抛
});

test('dirSizeLimited: 限额内返总大小 / 超限返 null / 坏目录返 -1', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'petl2d-'));
  fs.writeFileSync(path.join(dir, 'a.bin'), Buffer.alloc(100));
  fs.mkdirSync(path.join(dir, 'sub'));
  fs.writeFileSync(path.join(dir, 'sub', 'b.bin'), Buffer.alloc(50));
  assert.strictEqual(dirSizeLimited(dir, 1000), 150);
  assert.strictEqual(dirSizeLimited(dir, 120), null);  // 超限早退
  assert.strictEqual(dirSizeLimited(path.join(dir, 'nope'), 1000), -1); // FS 错误≠超限
  fs.rmSync(dir, { recursive: true, force: true });
});

test('findModel3Json: 顶层/嵌套/限深/没有', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'petl2db-'));
  fs.mkdirSync(path.join(dir, 'Pack', 'Model'), { recursive: true });
  fs.writeFileSync(path.join(dir, 'Pack', 'Model', 'hero.model3.json'), '{}');
  const hit = findModel3Json(dir, 4);
  assert.ok(hit && /hero\.model3\.json$/.test(hit), hit);
  assert.strictEqual(findModel3Json(dir, 1), null); // 深度不够
  fs.writeFileSync(path.join(dir, 'top.model3.json'), '{}');
  assert.ok(/top\.model3\.json$/.test(findModel3Json(dir, 4))); // 优先顶层
  const empty = fs.mkdtempSync(path.join(os.tmpdir(), 'petl2dc-'));
  assert.strictEqual(findModel3Json(empty, 4), null);
  fs.rmSync(dir, { recursive: true, force: true });
  fs.rmSync(empty, { recursive: true, force: true });
});
