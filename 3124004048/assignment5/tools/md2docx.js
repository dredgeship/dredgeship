// Markdown -> DOCX（针对 docs/答辩技术提要.md 的语法子集）
// 用法: node tools/md2docx.js <in.md> <out.docx>
const fs = require('fs');
const path = require('path');
const {
  Document, Packer, Paragraph, TextRun, Table, TableRow, TableCell,
  AlignmentType, LevelFormat, BorderStyle, WidthType, ShadingType,
  HeadingLevel, VerticalAlign, ImageRun,
} = require('docx');

const CN = '微软雅黑';
const MONO = 'Consolas';
const CONTENT_W = 9360;   // Letter 8.5in - 2*1in 边距

// --- 行内解析：**粗体** / `代码` ---
function runs(text, base = {}) {
  const out = [];
  const re = /(\*\*[^*]+\*\*|`[^`]+`)/g;
  let last = 0, m;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) out.push(new TextRun({ text: text.slice(last, m.index), ...base }));
    const tok = m[0];
    if (tok.startsWith('**')) {
      out.push(new TextRun({ text: tok.slice(2, -2), bold: true, ...base }));
    } else {
      out.push(new TextRun({ text: tok.slice(1, -1), font: MONO, ...base, size: 19 }));
    }
    last = m.index + tok.length;
  }
  if (last < text.length) out.push(new TextRun({ text: text.slice(last), ...base }));
  return out.length ? out : [new TextRun({ text: '', ...base })];
}

// --- 表格 ---
function parseTable(lines) {
  const rows = lines
    .filter((l) => !/^\|[\s:|-]+\|$/.test(l.trim()))
    .map((l) => l.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map((c) => c.trim()));
  if (!rows.length) return null;

  const cols = Math.max(...rows.map((r) => r.length));
  const colW = Math.floor(CONTENT_W / cols);
  const columnWidths = Array(cols).fill(colW);
  columnWidths[cols - 1] = CONTENT_W - colW * (cols - 1);

  const border = { style: BorderStyle.SINGLE, size: 1, color: 'BFBFBF' };
  const borders = { top: border, bottom: border, left: border, right: border };

  return new Table({
    width: { size: CONTENT_W, type: WidthType.DXA },
    columnWidths,
    rows: rows.map((cells, ri) =>
      new TableRow({
        tableHeader: ri === 0,
        children: columnWidths.map((w, ci) =>
          new TableCell({
            borders,
            width: { size: w, type: WidthType.DXA },
            shading: ri === 0 ? { fill: 'E8F0FF', type: ShadingType.CLEAR } : undefined,
            margins: { top: 70, bottom: 70, left: 110, right: 110 },
            verticalAlign: VerticalAlign.CENTER,
            children: [
              new Paragraph({
                spacing: { before: 0, after: 0 },
                children: runs(cells[ci] || '', { size: 19, bold: ri === 0 }),
              }),
            ],
          })
        ),
      })
    ),
  });
}

// --- PNG 尺寸（IHDR：宽 16-20 字节，高 20-24 字节，大端） ---
function pngSize(buf) {
  return { w: buf.readUInt32BE(16), h: buf.readUInt32BE(20) };
}

// --- 图片段落（按内容宽度等比缩放） ---
function imageParagraph(imgPath, alt) {
  const data = fs.readFileSync(imgPath);
  const { w, h } = pngSize(data);
  const maxW = 820;   // 约 6.5 英寸 @96dpi
  const scale = w > maxW ? maxW / w : 1;
  return new Paragraph({
    alignment: AlignmentType.CENTER,
    spacing: { before: 120, after: 120 },
    children: [new ImageRun({
      type: 'png',
      data,
      transformation: { width: Math.round(w * scale), height: Math.round(h * scale) },
      altText: { title: alt, description: alt, name: alt },
    })],
  });
}

// --- 主解析 ---
function parse(md, baseDir) {
  const lines = md.split(/\r?\n/);
  const children = [];
  let i = 0;
  let bulletRef = 0;

  while (i < lines.length) {
    const line = lines[i];
    const t = line.trim();

    if (!t) { i++; continue; }

    // 图片
    const img = /^!\[([^\]]*)\]\(([^)]+)\)$/.exec(t);
    if (img) {
      children.push(imageParagraph(path.join(baseDir, img[2]), img[1] || 'figure'));
      i++;
      continue;
    }

    // 代码块
    if (t.startsWith('```')) {
      i++;
      const buf = [];
      while (i < lines.length && !lines[i].trim().startsWith('```')) { buf.push(lines[i]); i++; }
      i++;
      if (buf.length) {
        buf.forEach((l) => children.push(new Paragraph({
          shading: { fill: 'F5F5F5', type: ShadingType.CLEAR },
          spacing: { before: 0, after: 0 },
          indent: { left: 200 },
          children: [new TextRun({ text: l || ' ', font: MONO, size: 18 })],
        })));
        children.push(new Paragraph({ spacing: { after: 100 }, children: [] }));
      }
      continue;
    }

    // 表格
    if (t.startsWith('|') && i + 1 < lines.length && /^\|[\s:|-]+\|$/.test(lines[i + 1].trim())) {
      const buf = [];
      while (i < lines.length && lines[i].trim().startsWith('|')) { buf.push(lines[i]); i++; }
      const tbl = parseTable(buf);
      if (tbl) {
        children.push(tbl);
        children.push(new Paragraph({ spacing: { after: 120 }, children: [] }));
      }
      continue;
    }

    // 标题
    const h = /^(#{1,4})\s+(.*)$/.exec(t);
    if (h) {
      const lvl = h[1].length;
      const text = h[2].replace(/\*\*/g, '');
      const map = { 1: HeadingLevel.HEADING_1, 2: HeadingLevel.HEADING_2, 3: HeadingLevel.HEADING_3, 4: HeadingLevel.HEADING_4 };
      children.push(new Paragraph({
        heading: map[lvl],
        spacing: { before: lvl === 1 ? 0 : 240, after: 120 },
        children: [new TextRun({ text, bold: true, font: CN, size: lvl === 1 ? 36 : lvl === 2 ? 28 : 24 })],
      }));
      i++;
      continue;
    }

    // 引用
    if (t.startsWith('>')) {
      children.push(new Paragraph({
        spacing: { before: 60, after: 60 },
        indent: { left: 300 },
        border: { left: { style: BorderStyle.SINGLE, size: 12, color: '3B5BDB', space: 8 } },
        children: runs(t.replace(/^>\s?/, ''), { size: 20, color: '444444' }),
      }));
      i++;
      continue;
    }

    // 列表
    if (/^[-*]\s+/.test(t)) {
      children.push(new Paragraph({
        numbering: { reference: 'bul', level: 0 },
        spacing: { before: 30, after: 30 },
        children: runs(t.replace(/^[-*]\s+/, ''), { size: 21 }),
      }));
      i++;
      continue;
    }

    // 有序列表
    if (/^\d+\.\s+/.test(t)) {
      children.push(new Paragraph({
        numbering: { reference: 'num', level: 0 },
        spacing: { before: 30, after: 30 },
        children: runs(t.replace(/^\d+\.\s+/, ''), { size: 21 }),
      }));
      i++;
      continue;
    }

    // 分隔线
    if (/^---+$/.test(t)) {
      children.push(new Paragraph({
        spacing: { before: 160, after: 160 },
        border: { bottom: { style: BorderStyle.SINGLE, size: 6, color: 'D0D0D0', space: 1 } },
        children: [],
      }));
      i++;
      continue;
    }

    // 普通段落
    children.push(new Paragraph({
      spacing: { before: 60, after: 60, line: 300 },
      children: runs(t, { size: 21 }),
    }));
    i++;
  }

  return children;
}

async function main() {
  const [inp, outp] = process.argv.slice(2);
  if (!inp || !outp) { console.error('用法: node md2docx.js in.md out.docx'); process.exit(1); }
  const md = fs.readFileSync(inp, 'utf8');
  const baseDir = path.dirname(path.resolve(inp));

  const doc = new Document({
    styles: {
      default: { document: { run: { font: CN, size: 21 } } },
      paragraphStyles: [
        { id: 'Heading1', name: 'Heading 1', basedOn: 'Normal', next: 'Normal', quickFormat: true,
          run: { size: 36, bold: true, font: CN }, paragraph: { spacing: { before: 0, after: 140 }, outlineLevel: 0 } },
        { id: 'Heading2', name: 'Heading 2', basedOn: 'Normal', next: 'Normal', quickFormat: true,
          run: { size: 28, bold: true, font: CN }, paragraph: { spacing: { before: 260, after: 120 }, outlineLevel: 1 } },
        { id: 'Heading3', name: 'Heading 3', basedOn: 'Normal', next: 'Normal', quickFormat: true,
          run: { size: 24, bold: true, font: CN }, paragraph: { spacing: { before: 200, after: 100 }, outlineLevel: 2 } },
        { id: 'Heading4', name: 'Heading 4', basedOn: 'Normal', next: 'Normal', quickFormat: true,
          run: { size: 22, bold: true, font: CN }, paragraph: { spacing: { before: 160, after: 80 }, outlineLevel: 3 } },
      ],
    },
    numbering: {
      config: [
        { reference: 'bul', levels: [{ level: 0, format: LevelFormat.BULLET, text: '•', alignment: AlignmentType.LEFT,
          style: { paragraph: { indent: { left: 480, hanging: 240 } } } }] },
        { reference: 'num', levels: [{ level: 0, format: LevelFormat.DECIMAL, text: '%1.', alignment: AlignmentType.LEFT,
          style: { paragraph: { indent: { left: 480, hanging: 240 } } } }] },
      ],
    },
    sections: [{
      properties: {
        page: { size: { width: 12240, height: 15840 }, margin: { top: 1440, right: 1440, bottom: 1440, left: 1440 } },
      },
      children: parse(md, baseDir),
    }],
  });

  const buf = await Packer.toBuffer(doc);
  fs.writeFileSync(outp, buf);
  console.log(`已生成 ${outp} (${(buf.length / 1024).toFixed(0)} KB)`);
}

main().catch((e) => { console.error(e); process.exit(1); });
