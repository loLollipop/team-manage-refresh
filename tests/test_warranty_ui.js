const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const redeemJs = fs.readFileSync(
    path.join(__dirname, '..', 'app', 'static', 'js', 'redeem.js'),
    'utf8',
);
const redeemHtml = fs.readFileSync(
    path.join(__dirname, '..', 'app', 'templates', 'user', 'redeem.html'),
    'utf8',
);

test('warranty form requires separate email and code fields', () => {
    assert.match(redeemHtml, /id="warrantyEmail"[^>]+required/);
    assert.match(redeemHtml, /id="warrantyCode"[^>]+required/);
    assert.doesNotMatch(redeemHtml, /id="warrantyInput"/);
});

test('warranty request always submits the email-code pair', () => {
    const start = redeemJs.indexOf('async function checkWarranty()');
    const end = redeemJs.indexOf('// 显示质保查询结果', start);
    const body = redeemJs.slice(start, end);

    assert.match(body, /getElementById\('warrantyEmail'\)/);
    assert.match(body, /getElementById\('warrantyCode'\)/);
    assert.match(body, /if \(!email \|\| !code\)/);
    assert.match(body, /JSON\.stringify\(\{\s*email,\s*code\s*\}\)/s);
    assert.doesNotMatch(body, /includes\('@'\)/);
});

test('successful redemption pre-fills both warranty credentials', () => {
    const start = redeemJs.indexOf('async function goToWarrantyFromSuccess()');
    const body = redeemJs.slice(start);

    assert.match(body, /warrantyEmail\.value = currentEmail/);
    assert.match(body, /warrantyCode\.value = currentCode/);
    assert.match(body, /await checkWarranty\(\)/);
});

test('confirmed and unknown invitation instructions survive HTTP error formatting', () => {
    const start = redeemJs.indexOf('function isTechnicalLogMessage(');
    const end = redeemJs.indexOf('function getFriendlyWarrantyErrorMessage(', start);
    const context = vm.createContext({});
    vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'app', 'static', 'js', 'common.js'), 'utf8'), context);
    vm.runInContext(redeemJs.slice(start, end), context);
    for (const status of [409, 500]) {
        for (const message of ['邀请结果尚未确认，已保留席位，请联系管理员核对。',
            '邀请已确认发送，但本地兑换记录保存失败，请勿重复兑换。']) {
            assert.equal(context.getFriendlyRedeemErrorMessage(message, status), message);
        }
    }
});
