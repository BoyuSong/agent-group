const {mathjax} = require('mathjax-full/js/mathjax.js');
const {TeX} = require('mathjax-full/js/input/tex.js');
const {SVG} = require('mathjax-full/js/output/svg.js');
const {liteAdaptor} = require('mathjax-full/js/adaptors/liteAdaptor.js');
const {RegisterHTMLHandler} = require('mathjax-full/js/handlers/html.js');
const {AllPackages} = require('mathjax-full/js/input/tex/AllPackages.js');
const sharp = require('sharp');
const fs = require('fs');
(async () => {
  const expressions = JSON.parse(fs.readFileSync(0, 'utf8'));
  if (!Array.isArray(expressions) || expressions.length > 12) throw Error('Too many expressions');
  const adaptor = liteAdaptor();
  RegisterHTMLHandler(adaptor);
  const doc = mathjax.document('', {InputJax: new TeX({packages: AllPackages.filter(name => !["noerrors", "noundefined"].includes(name)), maxBuffer: 16000}), OutputJax: new SVG({fontCache: 'none'})});
  if (process.argv.includes('--separate')) {
    const images = [];
    for (const tex of expressions) {
      try {
        if (typeof tex !== 'string' || tex.length > 6000) throw Error('Expression too large');
        const node = doc.convert(tex, {display:true, em:28, ex:14, containerWidth:1200});
        const svg = adaptor.outerHTML(adaptor.firstChild(node));
        if (svg.includes('data-mjx-error')) throw Error('Unsupported TeX');
        const image = await sharp(Buffer.from(svg), {density:180})
          .resize({width:1500, height:1200, fit:'inside', withoutEnlargement:true})
          .flatten({background:'#ffffff'})
          .extend({top:18,bottom:18,left:24,right:24,background:'#ffffff'})
          .png().toBuffer();
        images.push(image.toString('base64'));
      } catch (_) { images.push(''); }
    }
    process.stdout.write(JSON.stringify(images));
    return;
  }
  const tiles = [];
  let width = 480, height = 24;
  for (let i = 0; i < expressions.length; i++) {
    const tex = expressions[i];
    if (typeof tex !== 'string' || tex.length > 6000) throw Error('Expression too large');
    const node = doc.convert(tex, {display: true, em: 28, ex: 14, containerWidth: 1200});
    const svg = adaptor.outerHTML(adaptor.firstChild(node));
    if (svg.includes('data-mjx-error')) throw Error('Unsupported TeX');
    let tile = await sharp(Buffer.from(svg), {density: 180}).resize({width: 1500, height: 1200, fit: 'inside', withoutEnlargement: true}).png().toBuffer();
    const meta = await sharp(tile).metadata();
    tiles.push({input: tile, left: 100, top: height});
    const label = `<svg width="80" height="44"><text x="8" y="32" font-size="26" fill="#111">(${i + 1})</text></svg>`;
    tiles.push({input: Buffer.from(label), left: 12, top: height});
    width = Math.max(width, meta.width + 128);
    height += Math.max(meta.height, 44) + 28;
    if (height > 12000) throw Error('Image too tall');
  }
  const image = await sharp({create: {width, height, channels: 4, background: '#ffffff'}}).composite(tiles).png().toBuffer();
  process.stdout.write(image);
})().catch(err => {process.stderr.write(err.message); process.exitCode = 1;});
