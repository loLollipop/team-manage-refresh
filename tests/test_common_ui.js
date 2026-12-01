const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const root = path.join(__dirname, '..');
const common = fs.readFileSync(path.join(root, 'app/static/js/common.js'), 'utf8');
const context = vm.createContext({});
vm.runInContext(common, context);

test('shared escaping preserves values and neutralizes HTML and attributes', () => {
    assert.equal(context.escapeHtml(null), '');
    assert.equal(context.escapeHtml(undefined), '');
    assert.equal(context.escapeHtml(0), '0');
    assert.equal(context.escapeHtml(false), 'false');
    assert.equal(context.escapeHtml(`<img src="x" onerror='attack()'>&`),
        '&lt;img src=&quot;x&quot; onerror=&#039;attack()&#039;&gt;&amp;');
});

test('shared error extraction supports nested API and validation errors', () => {
    const errors = {detail: [{msg: '邮箱格式错误'}, {error: {message: '请求受限'}}, {detail: '稍后重试'}]};
    assert.equal(context.normalizeRawErrorMessage(errors), '邮箱格式错误；请求受限；稍后重试');
    assert.equal(context.normalizeRawErrorMessage(JSON.stringify({error: JSON.stringify({message: '  临时\n失败  '})})), '临时 失败');
    assert.equal(context.normalizeRawErrorMessage({detail: [{msg: 0}]}), '0');
    assert.equal(context.normalizeRawErrorMessage(null), '');
    assert.equal(context.normalizeRawErrorMessage('not {json}'), 'not {json}');
});

test('both entry templates load common helpers before their page scripts', () => {
    for (const [template, script] of [['base.html', 'main.js'], ['user/redeem.html', 'redeem.js']]) {
        const html = fs.readFileSync(path.join(root, 'app/templates', template), 'utf8');
        const commonIndex = html.indexOf('/static/js/common.js');
        assert.ok(commonIndex >= 0);
        assert.ok(commonIndex < html.indexOf(`/static/js/${script}`));
        assert.equal(html.match(/\/static\/js\/common\.js/g).length, 1);
    }
});
