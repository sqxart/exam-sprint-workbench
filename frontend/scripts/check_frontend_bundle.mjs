import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join, relative } from 'node:path'

const distDir = join(process.cwd(), 'dist')
const assetsDir = join(distDir, 'assets')

function walk(dir) {
  const out = []
  for (const name of readdirSync(dir)) {
    const full = join(dir, name)
    const st = statSync(full)
    if (st.isDirectory()) out.push(...walk(full))
    else out.push(full)
  }
  return out
}

const files = walk(distDir)
const forbiddenCdn = /(cdn\.jsdelivr|unpkg\.com|googleapis\.com)/i
const cdnHits = []

for (const file of files) {
  if (!/\.(html|js|css|svg)$/i.test(file)) continue
  const text = readFileSync(file, 'utf-8')
  if (forbiddenCdn.test(text)) {
    cdnHits.push(relative(distDir, file))
  }
}

if (cdnHits.length > 0) {
  console.error('OFFLINE_GATE_FAIL: 检测到外部 CDN 引用:', cdnHits)
  process.exit(1)
}

const indexHtml = readFileSync(join(distDir, 'index.html'), 'utf-8')
const entryMatches = [...indexHtml.matchAll(/assets\/([^"']+\.(?:js|css))/g)].map(m => m[1])
if (entryMatches.length === 0) {
  console.error('OFFLINE_GATE_FAIL: 未能在 dist/index.html 找到主入口资源')
  process.exit(1)
}

const lazyTokenPattern = /\b(katex|mermaid)\b/i
const entryViolations = []
for (const assetName of entryMatches) {
  const content = readFileSync(join(assetsDir, assetName), 'utf-8')
  if (lazyTokenPattern.test(content)) {
    entryViolations.push(assetName)
  }
}

if (entryViolations.length > 0) {
  console.error('LAZY_CHUNK_GATE_FAIL: 主入口资源不得包含 katex/mermaid 代码或样式:', entryViolations)
  process.exit(1)
}

const assetNames = readdirSync(assetsDir)
const hasWoff2 = assetNames.some(name => name.endsWith('.woff2') && /katex/i.test(name))
if (!hasWoff2) {
  console.error('KATEX_FONT_GATE_FAIL: dist/assets 中未打包本地 KaTeX woff2 字体')
  process.exit(1)
}

console.log(
  JSON.stringify(
    {
      ok: true,
      entry_assets: entryMatches,
      total_files: files.length,
      katex_woff2_count: assetNames.filter(name => name.endsWith('.woff2') && /katex/i.test(name)).length,
      cdn_hits: 0,
    },
    null,
    2,
  ),
)
