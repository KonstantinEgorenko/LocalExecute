import { mkdir, readFile, writeFile, copyFile } from 'node:fs/promises';
import { deflateSync } from 'node:zlib';

const path = relative => new URL(relative, import.meta.url);
const dist = path('./dist/');
await mkdir(dist, {recursive: true});
const controlRoom = path('../localexecute_ui/static/');
const html = await readFile(new URL('index.html', controlRoom), 'utf8');
await writeFile(new URL('index.html', dist), html
    .replace('LocalExecute — Control Room', 'LocalExecute: Autonomous Agent Harness')
    .replace('Демо-режим', 'LocalExecute Core')
    .replace('<body>', '<body data-swarm-desktop="true">')
    .replace(/<main class="central"[\s\S]*?(?=<div id="toast")/, '<main class="central" id="desktop-view"></main></div></div>\n')
    .replace('<link rel="stylesheet" href="/styles.css"/>', '<link rel="stylesheet" href="/styles.css"/>\n<link rel="stylesheet" href="/desktop.css"/>')
    .replace('<script defer src="/app.js"></script>', '<script defer src="/app.js"></script>\n<script defer src="/desktop.js"></script>'));
await copyFile(new URL('styles.css', controlRoom), new URL('styles.css', dist));
await copyFile(new URL('app.js', controlRoom), new URL('app.js', dist));
await copyFile(path('./desktop.js'), new URL('desktop.js', dist));
await copyFile(path('./desktop.css'), new URL('desktop.css', dist));

// Windows application icon, using the Control Room colors.
function chunk(type, data) {
    const name = Buffer.from(type);
    let crc = 0xffffffff;
    for (const byte of Buffer.concat([name, data])) {
        crc ^= byte;
        for (let bit = 0; bit < 8; bit++) crc = (crc >>> 1) ^ ((crc & 1) ? 0xedb88320 : 0);
    }
    const prefix = Buffer.alloc(4);
    prefix.writeUInt32BE(data.length);
    const suffix = Buffer.alloc(4);
    suffix.writeUInt32BE((crc ^ 0xffffffff) >>> 0);
    return Buffer.concat([prefix, name, data, suffix]);
}
const size = 64;
const header = Buffer.alloc(13);
header.writeUInt32BE(size);
header.writeUInt32BE(size, 4);
header[8] = 8;
header[9] = 6;
const pixels = Buffer.alloc(size * (1 + size * 4));
for (let y = 0; y < size; y++) {
    for (let x = 0; x < size; x++) {
        const radius = Math.max(Math.abs(x - 31.5), Math.abs(y - 31.5));
        if (radius > 28) continue;
        const [r, g, b] = radius >= 24 || Math.abs(x + y - 63) < 4 ? [104, 222, 192] : [20, 29, 43];
        pixels.set([r, g, b, 255], y * (1 + size * 4) + 1 + x * 4);
    }
}
const png = Buffer.concat([Buffer.from('89504e470d0a1a0a', 'hex'), chunk('IHDR', header),
    chunk('IDAT', deflateSync(pixels)), chunk('IEND', Buffer.alloc(0))]);
const ico = Buffer.alloc(22);
ico.writeUInt16LE(1, 2);
ico.writeUInt16LE(1, 4);
ico[6] = ico[7] = size;
ico.writeUInt16LE(1, 10);
ico.writeUInt16LE(32, 12);
ico.writeUInt32LE(png.length, 14);
ico.writeUInt32LE(ico.length, 18);
await mkdir(path('./src-tauri/icons/'), {recursive: true});
await writeFile(path('./src-tauri/icons/icon.ico'), Buffer.concat([ico, png]));
