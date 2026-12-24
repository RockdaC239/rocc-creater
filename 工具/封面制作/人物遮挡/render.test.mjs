import { fileURLToPath } from "node:url";

import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtemp, readFile, readdir, rm, stat, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import test from 'node:test';
import sharp from 'sharp';

test('使用现成人像蒙版完成穿插、保留未叠字像素，并导出精确比例', async () => {
  const root = await mkdtemp(join(tmpdir(), 'cover-'));
  try {
    const input = join(root, 'photo.png');
    const mask = join(root, 'mask.png');
    const output = join(root, 'out');
    const width = 420, height = 560;
    await sharp({ create: { width, height, channels: 3, background: '#204060' } }).png().toFile(input);
    await sharp(Buffer.from('<svg width="420" height="560"><ellipse cx="210" cy="292" rx="120" ry="185" fill="white"/></svg>'))
      .flatten({ background: '#000' }).greyscale().blur(3).png().toFile(mask);
    const autoConfig = join(root, 'auto.json');
    await writeFile(autoConfig, JSON.stringify({ title: { top: null }, subtitle: { xOffset: 0 } }));
    const run = spawnSync(process.execPath, [fileURLToPath(new URL('render.mjs', import.meta.url)), input,
      '生意惨淡', '本地自动合成\n快速改稿', output, '--config', autoConfig, '--ratio', '4:5', '--mask', mask, '--render-only'], { encoding: 'utf8' });
    assert.equal(run.status, 0, run.stderr);
    const final = join(output, 'cover.png');
    const { width: w, height: h } = await sharp(final).metadata();
    assert.deepEqual([w, h], [420, 525]);
    const { data, info } = await sharp(final).raw().toBuffer({ resolveWithObject: true });
    assert.deepEqual([...data.subarray(0, 3)], [32, 64, 96]);
    const report = JSON.parse(run.stdout);
    assert.ok(report.overlap > 0 && report.overlap < 0.25);
    assert.equal(report.maskSource, 'manual');
    const offset = (210 + (180 - report.crop.top) * w) * info.channels;
    assert.deepEqual([...data.subarray(offset, offset + 3)], [32, 64, 96]);
    const alpha = async name => sharp(join(output, name)).ensureAlpha().raw().toBuffer();
    const [big, small] = await Promise.all([alpha('title.svg'), alpha('subtitle.svg')]);
    let outsideDiff = 0;
    for (let y = 0; y < h; y++) {
      for (let x = 0; x < w; x++) {
        const sourcePixel = (y + report.crop.top) * width + x;
        const pixel = (y * w + x) * info.channels;
        if (big[sourcePixel * 4 + 3] || small[sourcePixel * 4 + 3]) continue;
        if (data[pixel] !== 32 || data[pixel + 1] !== 64 || data[pixel + 2] !== 96) outsideDiff++;
      }
    }
    assert.equal(outsideDiff, 0, '标题及阴影范围外逐像素保留原图');
    const inkRows = (pixels, rgb) => {
      const rows = [];
      for (let y = 0; y < height; y++) {
        let left = width;
        for (let x = 0; x < width; x++) {
          const offset = (y * width + x) * 4;
          if (pixels[offset + 3] >= 128 && rgb.every((channel, i) => pixels[offset + i] === channel)) {
            left = Math.min(left, x);
          }
        }
        if (left < width) rows.push({ left, y });
      }
      return rows;
    };
    const titleInk = inkRows(big, [255, 154, 16]);
    const subInk = inkRows(small, [255, 255, 255]);
    const split = subInk.findIndex((row, i) => i > 0 && row.y - subInk[i - 1].y > 1);
    assert.ok(split > 0, '副标题保留两行');
    for (const [left] of report.subtitle.rowBounds) {
      assert.equal(left, report.title.x, '显式 xOffset 为零时逐行左齐大标题字形边界');
    }
    const topMargin = titleInk[0].y - report.crop.top;
    const bottomMargin = report.crop.top + h - 1 - subInk.at(-1).y;
    assert.ok(bottomMargin >= topMargin, '副标题底部留白不少于大标题顶部留白');
    const trial = join(root, 'trial');
    const config = join(root, 'offset.json');
    await writeFile(config, JSON.stringify({ title: { top: null }, subtitle: { xOffset: 0.025 } }));
    const shifted = spawnSync(process.execPath, [fileURLToPath(new URL('render.mjs', import.meta.url)), input,
      '生意惨淡', '原图套版\n本地完成排版\n大标题自然藏到人物身后', trial,
      '--ratio', '4:5', '--mask', mask, '--config', config], { encoding: 'utf8' });
    assert.equal(shifted.status, 0, shifted.stderr);
    const shiftedReport = JSON.parse(shifted.stdout);
    assert.equal(shiftedReport.subtitle.lines, 3);
    assert.equal(shiftedReport.subtitle.x - report.subtitle.x, 11);
    assert.deepEqual(shiftedReport.title, report.title);
    const fixed = join(root, 'fixed');
    await writeFile(config, JSON.stringify({ title: { top: 0.065 } }));
    const anchored = spawnSync(process.execPath, [fileURLToPath(new URL('render.mjs', import.meta.url)), input,
      '生意惨淡', '固定顶部位置', fixed, '--mask', mask, '--config', config], { encoding: 'utf8' });
    assert.equal(anchored.status, 0, anchored.stderr);
    const fixedReport = JSON.parse(anchored.stdout);
    assert.equal(fixedReport.title.y - fixedReport.crop.top, 36, '顶部按560px画布的6.5%固定，不能跟随头部');
    const mtime = (await stat(final)).mtimeMs;
    const again = spawnSync(process.execPath, [fileURLToPath(new URL('render.mjs', import.meta.url)), input,
      '生意惨淡', '改稿', output, '--mask', mask], { encoding: 'utf8' });
    assert.notEqual(again.status, 0);
    assert.equal((await stat(final)).mtimeMs, mtime);
    assert.ok((await readdir(output)).includes('title.svg'));
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test('无人照片固定标题直接合成，render-only 无需蒙版缓存', async () => {
  const root = await mkdtemp(join(tmpdir(), 'cover-no-person-'));
  try {
    const input = join(root, 'empty.png');
    const output = join(root, 'out');
    await sharp({ create: { width: 420, height: 560, channels: 3, background: '#204060' } }).png().toFile(input);
    const run = spawnSync(process.execPath, [fileURLToPath(new URL('render.mjs', import.meta.url)), input,
      '教培新机', '无人照片也能制作封面\n字号和阴影跟随模板', output, '--cache-dir', join(root, 'no-cache'), '--render-only'], { encoding: 'utf8' });
    assert.equal(run.status, 0, run.stderr);
    const report = JSON.parse(run.stdout);
    assert.deepEqual(report.detection, []);
    assert.equal(report.needsMask, false);
    assert.equal(report.maskSource, 'skipped');
    assert.equal(report.maskPath, null);
    assert.equal(report.title.y, 36);
    const [first, second] = report.subtitle.rowBounds;
    for (const [left, , right] of [first, second]) {
      assert.ok(Math.abs((left + right) / 2 - 210) < 1e-8);
    }
    assert.ok(Math.abs(second[1] - first[3] - 22 * 420 / 1179) < 1e-8);
    assert.ok(Math.abs((first[1] + second[3]) / 2 - 1249.17 * 560 / 1572) < 1e-8);
    assert.ok(Math.abs(report.subtitle.size - 79.5263509006004 * 420 / 1179) < 1e-8);
    const subtitleSvg = await readFile(join(output, 'subtitle.svg'), 'utf8');
    assert.match(subtitleSvg, /opacity="0\.95"/);
    const [, blur] = subtitleSvg.match(/stdDeviation="([\d.]+)"/);
    const [, dx, dy] = subtitleSvg.match(/translate\(([\d.]+) ([\d.]+)\)/);
    assert.ok(Math.abs(Number(blur) - 4 * 420 / 1179) < 1e-8);
    assert.ok(Math.abs(Number(dx) - 5.5 * 420 / 1179) < 1e-8);
    assert.ok(Math.abs(Number(dy) - 4 * 420 / 1179) < 1e-8);

    const files = await readdir(output);
    assert.ok(files.includes('cover.png'));
    assert.ok(!files.includes('alpha-mask.png') && !files.includes('portrait.png'));
    assert.ok(!run.stderr.includes('[抠图]'));
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});
