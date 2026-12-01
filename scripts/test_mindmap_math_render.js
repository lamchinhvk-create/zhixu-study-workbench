const fs = require('fs');
const path = require('path');
const vm = require('vm');

const root = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'web', 'index.html'), 'utf8');
const start = html.indexOf('function esc(value)');
const marker = '/* --- end KaTeX math rendering helpers --- */';
const end = html.indexOf(marker);
if (start < 0 || end < 0) {
  console.error('FAIL  未找到公式渲染帮助函数');
  process.exit(1);
}
const code = html.slice(start, end + marker.length);
const katex = require(path.join(root, 'web', 'vendor', 'katex', 'katex.min.js'));
const sandbox = { katex: katex, console: console };
vm.createContext(sandbox);
vm.runInContext(code + '\nthis.renderMathText = renderMathText; this.mathLooksLike = mathLooksLike; this.mathTexNormalize = mathTexNormalize; this.mathPlainForCanvas = mathPlainForCanvas;', sandbox);

let pass = 0;
const fails = [];
function check(name, condition, detail) {
  if (condition) {
    pass += 1;
    console.log('PASS  ' + name);
  } else {
    fails.push(name);
    console.log('FAIL  ' + name + '  |  ' + String(detail || '').slice(0, 300));
  }
}
function visibleText(rendered) {
  return String(rendered || '')
    .replace(/<annotation\b[\s\S]*?<\/annotation>/g, '')
    .replace(/<[^>]*>/g, '')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&amp;/g, '&');
}

const titleSamples = [
  { text: '复变函数项级数与幂级数概念', expectMath: false },
  { text: '由复变函数序列构成级数，部分和与和函数；形如Σc_n(z-a)^n的级数称为幂级数', expectMath: true },
  { text: '若lim|c_{n+1}/c_n|=λ≠0，则收敛半径R=1/λ', expectMath: true },
  { text: '收敛范围是以原点（或a）为中心的圆域；幂级数 |z|<1', expectMath: true },
  { text: '和函数为1/(1-z)^2，且x²+y²≤∞', expectMath: true },
  { text: 'R=1/λ；Σ(-1)^n z^n/n', expectMath: true }
];

titleSamples.forEach(function (sample, index) {
  const rendered = sandbox.renderMathText(sample.text);
  const visible = visibleText(rendered);
  check('真实导图文本 ' + (index + 1) + ' ' + (sample.expectMath ? '生成 KaTeX' : '保持普通中文'),
    sample.expectMath ? rendered.indexOf('class="katex"') >= 0 : rendered.indexOf('class="katex"') < 0,
    rendered.slice(0, 160));
  check('真实导图文本 ' + (index + 1) + ' 中文不丢失',
    visible.indexOf('若') >= 0 || visible.indexOf('幂级数') >= 0 || visible.indexOf('收敛') >= 0
      || visible.indexOf('和函数') >= 0 || visible.indexOf('R=') >= 0 || visible.indexOf('复变函数') >= 0,
    visible.slice(0, 160));
  check('真实导图文本 ' + (index + 1) + ' 不残留 TeX 命令',
    !/(?:\\frac|\\sqrt|\\[A-Za-z]+|(?:\^|_)\{)/.test(visible), visible.slice(0, 160));
});

const explicit = sandbox.renderMathText('公式 $\\frac{a}{b}$ 与 \\(\\sqrt{x}\\)');
check('显式 $...$ 与 \\(...\\) 公式渲染',
  (explicit.match(/class="katex"/g) || []).length >= 2, explicit.slice(0, 200));
check('显式公式不显示原始定界符',
  visibleText(explicit).indexOf('$') < 0 && visibleText(explicit).indexOf('\\frac') < 0,
  visibleText(explicit));

check('普通中文不强行公式化',
  sandbox.renderMathText('这是一个普通节点').indexOf('class="katex"') < 0,
  sandbox.renderMathText('这是一个普通节点'));
check('PDF/AI 等缩写不误判为公式',
  !sandbox.mathLooksLike('PDF') && !sandbox.mathLooksLike('AI'),
  [sandbox.mathLooksLike('PDF'), sandbox.mathLooksLike('AI')]);
check('HTML 标签不会被当成公式执行',
  sandbox.renderMathText('<script>alert(1)</script>') === '&lt;script&gt;alert(1)&lt;/script&gt;',
  sandbox.renderMathText('<script>alert(1)</script>'));
check('Unicode 数学符号归一化',
  sandbox.mathTexNormalize('Σc_n') === '\\Sigma c_n'
    && sandbox.mathTexNormalize('R=1/λ≠0').indexOf('\\lambda') >= 0
    && sandbox.mathTexNormalize('R=1/λ≠0').indexOf('\\ne') >= 0,
  [sandbox.mathTexNormalize('Σc_n'), sandbox.mathTexNormalize('R=1/λ≠0')]);
const invalid = sandbox.renderMathText('$\\notacommand{x}$');
check('非法公式安全降级不抛错',
  invalid.indexOf('math-fallback') >= 0 && invalid.indexOf('notacommand') >= 0,
  invalid.slice(0, 180));
check('换行保留为 HTML 换行',
  sandbox.renderMathText('第一行\n第二行').indexOf('<br>') >= 0,
  sandbox.renderMathText('第一行\n第二行'));
check('导出用文本不残留 TeX 源码',
  ['Σc_n(z-a)^n', 'lim|c_{n+1}/c_n|=λ≠0', '$\\frac{a}{b}$'].every(function (sample) {
    const plain = sandbox.mathPlainForCanvas(sample);
    return plain.indexOf('$') < 0 && plain.indexOf('\\') < 0 && plain.indexOf('_') < 0 && plain.indexOf('^') < 0;
  }),
  ['Σc_n(z-a)^n', 'lim|c_{n+1}/c_n|=λ≠0', '$\\frac{a}{b}$'].map(sandbox.mathPlainForCanvas));
check('导出用文本保留上下标与运算符',
  sandbox.mathPlainForCanvas('Σc_n(z-a)^n').indexOf('ₙ') >= 0
    && sandbox.mathPlainForCanvas('Σc_n(z-a)^n').indexOf('ⁿ') >= 0
    && sandbox.mathPlainForCanvas('lim|c_{n+1}/c_n|=λ≠0').indexOf('ₙ₊₁') >= 0,
  [sandbox.mathPlainForCanvas('Σc_n(z-a)^n'), sandbox.mathPlainForCanvas('lim|c_{n+1}/c_n|=λ≠0')]);

console.log('\n== ' + pass + ' PASS / ' + fails.length + ' FAIL');
if (fails.length) process.exit(1);
