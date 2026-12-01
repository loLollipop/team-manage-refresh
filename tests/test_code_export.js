const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const template = fs.readFileSync(path.join(__dirname, '../app/templates/admin/codes/index.html'), 'utf8');
const source = template.slice(template.indexOf('async function exportCodes()'), template.indexOf('// 编辑兑换码'));

for (const search of ['', '?search=A%2BB&status_filter=unused&page=3']) {
    test(`export retains selected filters: ${search || 'none'}`, async () => {
        let requested;
        let clicked = false;
        const context = vm.createContext({
            window: {location: {search}}, URLSearchParams,
            fetch: async url => { requested = url; return {ok: true, blob: async () => ({})}; },
            URL: {createObjectURL: () => 'blob:test', revokeObjectURL: () => {}},
            document: {body: {appendChild() {}, removeChild() {}}, createElement: () => ({click() { clicked = true; }})},
            showToast() {},
        });
        vm.runInContext(source, context);
        await context.exportCodes();
        const url = new URL(requested, 'http://localhost');
        const original = new URLSearchParams(search);
        assert.equal(url.pathname, '/admin/codes/export');
        assert.equal(url.searchParams.get('search'), original.get('search'));
        assert.equal(url.searchParams.get('status_filter'), original.get('status_filter'));
        assert.equal(url.searchParams.has('page'), false);
        assert.equal(clicked, true);
    });
}
