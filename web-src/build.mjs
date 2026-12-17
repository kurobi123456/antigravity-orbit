import esbuild from 'esbuild';
import { execFileSync } from 'node:child_process';
import { createRequire } from 'node:module';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const rootDir = path.resolve(__dirname, '..');
const outDir = path.join(rootDir, 'ui');
const outFile = path.join(outDir, 'monitor.html');

async function bundle() {
  const jsResult = await esbuild.build({
    entryPoints: [path.join(__dirname, 'src', 'main.js')],
    bundle: true,
    minify: true,
    format: 'iife',
    target: ['es2020'],
    write: false,
    platform: 'browser',
  });

  const cssRaw = fs.readFileSync(path.join(__dirname, 'src', 'styles.css'), 'utf8');
  const cssResult = await esbuild.transform(cssRaw, {
    loader: 'css',
    minify: true,
  });

  return [jsResult.outputFiles[0].text, cssResult.code];
}

// 部分 Windows 环境禁止 Node 创建匿名管道，改用同版本 CLI 和文件输出。
function bundleWithFiles() {
  const binary = createRequire(import.meta.url).resolve(`@esbuild/win32-${process.arch}/esbuild.exe`);
  const temp = fs.mkdtempSync(path.join(__dirname, '.build-'));
  try {
    return ['main.js', 'styles.css'].map(file => {
      const out = path.join(temp, file);
      const flags = file.endsWith('.js') ? ['--bundle', '--format=iife', '--platform=browser'] : [];
      execFileSync(binary, [path.join(__dirname, 'src', file), ...flags, '--minify',
        '--target=es2020', `--outfile=${out}`], { stdio: 'inherit', windowsHide: true });
      return fs.readFileSync(out, 'utf8');
    });
  } finally {
    fs.rmSync(temp, { recursive: true, force: true });
  }
}

const [jsCode, cssCode] = await bundle().catch(error => {
  if (process.platform !== 'win32' || error.code !== 'EPERM') throw error;
  return bundleWithFiles();
});
const template = fs.readFileSync(path.join(__dirname, 'src', 'template.html'), 'utf8');

const html = template
  .replace('/*__INLINE_CSS__*/', () => cssCode)
  .replace('/*__INLINE_JS__*/', () => jsCode);

fs.mkdirSync(outDir, { recursive: true });
fs.writeFileSync(outFile, html, 'utf8');

const sizeKb = (Buffer.byteLength(html, 'utf8') / 1024).toFixed(2);
console.log(`Built ${outFile} (${sizeKb} KB)`);
