const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const MAIN_JS = fs.readFileSync(path.join(__dirname, '..', 'app', 'static', 'js', 'main.js'), 'utf8');
const encoder = new TextEncoder();

function element() {
    return {
        style: {},
        textContent: '',
        innerHTML: '',
        disabled: false,
        value: '',
        files: [],
        children: [],
        insertBefore(child) { this.children.unshift(child); },
        appendChild(child) { this.children.push(child); },
        removeChild() {},
        classList: { add() {}, remove() {}, contains() { return false; } },
        setAttribute() {},
        removeAttribute() {},
        addEventListener() {},
        querySelector() { return null; },
        querySelectorAll() { return []; },
    };
}

function byteReader(chunks) {
    let index = 0;
    let released = false;
    return {
        get released() { return released; },
        async read() {
            if (index >= chunks.length) return { done: true };
            const chunk = chunks[index++];
            if (chunk instanceof Error) throw chunk;
            return { value: chunk, done: false };
        },
        releaseLock() { released = true; },
    };
}

function makeResponse(chunks) {
    const reader = byteReader(chunks);
    return { ok: true, body: { getReader: () => reader }, reader };
}

function makeHarness({ response, jsonContent = '[{"access_token":"token"}]' }) {
    const ids = [
        'batchProgressContainer', 'batchProgressBar', 'batchProgressStage', 'batchProgressPercent',
        'batchSuccessCount', 'batchFailedCount', 'batchResultsContainer', 'batchResults',
        'batchFinalSummary', 'batchResultsBody', 'jsonImportFile', 'batchImportForm', 'jsonImportFileName',
    ];
    const nodes = Object.fromEntries(ids.map(id => [id, element()]));
    const button = element();
    button.textContent = '批量导入';
    const form = nodes.batchImportForm;
    form.batchContent = { value: 'token-a\ntoken-b' };
    form.querySelector = () => button;
    form.reset = () => { form.resetCount = (form.resetCount || 0) + 1; };
    nodes.jsonImportFile.files = [{ name: 'teams.json', text: async () => jsonContent }];
    const toasts = [];
    const timers = [];
    const document = {
        body: { dataset: {}, classList: { add() {}, remove() {}, contains() { return false; } }, style: {} },
        documentElement: { classList: { add() {}, remove() {} } },
        getElementById(id) { return nodes[id] || null; },
        createElement: element,
        querySelector() { return null; },
        querySelectorAll() { return []; },
        addEventListener() {},
        removeEventListener() {},
    };
    const context = {
        document,
        window: { location: { pathname: '/admin/teams', reload() {} } },
        location: { reload() {} },
        fetch: async () => response,
        showToast: (message, type) => toasts.push({ message, type }),
        TextDecoder,
        TextEncoder,
        console: { error() {}, warn() {}, log() {} },
        setTimeout(callback, delay) { timers.push({ callback, delay }); return timers.length; },
        clearTimeout() {},
        confirm: () => true,
        localStorage: { getItem() { return null; }, setItem() {} },
        URL: { createObjectURL() { return ''; }, revokeObjectURL() {} },
        Blob,
        navigator: {},
    };
    context.window.window = context.window;
    vm.createContext(context);
    vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'app/static/js/common.js'), 'utf8'), context);
    vm.runInContext(MAIN_JS, context, { filename: 'main.js' });
    context.showToast = (message, type) => toasts.push({ message, type });
    return { context, nodes, form, button, toasts, timers, response };
}

async function invoke(kind, harness) {
    if (kind === 'batch') {
        await harness.context.handleBatchImport({ target: harness.form, preventDefault() {} });
    } else {
        await harness.context.handleJsonFileImport();
    }
}

for (const kind of ['batch', 'json']) {
    test(`${kind}: accepts UTF-8 one-byte NDJSON chunks and final finish without newline`, async () => {
        const stream = [
            JSON.stringify({ type: 'start', total: 1 }),
            JSON.stringify({ type: 'progress', current: 1, total: 1, success_count: 1, failed_count: 0, last_result: { success: true, email: '用户@example.com' } }),
            JSON.stringify({ type: 'finish', total: 1, success_count: 1, failed_count: 0 }),
        ].join('\n');
        const response = makeResponse(Array.from(encoder.encode(stream), byte => Uint8Array.of(byte)));
        const h = makeHarness({ response });

        await invoke(kind, h);

        assert.equal(h.nodes.batchProgressStage.textContent, '导入完成');
        assert.equal(h.nodes.batchFinalSummary.textContent, '总数: 1 | 成功: 1 | 失败: 0');
        assert.equal(h.toasts.filter(item => item.type === 'success').length, 1);
        assert.match(h.nodes.batchResultsBody.children[0].innerHTML, /用户@example.com/);
        assert.equal(h.timers.length, 1);
        assert.equal(h.form.resetCount || 0, kind === 'batch' ? 1 : 0);
        assert.equal(h.button.disabled, false);
        assert.equal(response.reader.released, true);
    });

    test(`${kind}: reports premature EOF and preserves input`, async () => {
        const partialStream = [
            JSON.stringify({ type: 'start', total: 1 }),
            JSON.stringify({ type: 'progress', current: 1, total: 1, success_count: 1, failed_count: 0, last_result: { success: true, email: 'shown@example.com' } }),
        ].join('\n') + '\n';
        const response = makeResponse([encoder.encode(partialStream)]);
        const h = makeHarness({ response });
        h.nodes.batchFinalSummary.textContent = '旧汇总';
        const originalFile = h.nodes.jsonImportFile.files[0];

        await invoke(kind, h);

        assert.equal(h.nodes.batchProgressStage.textContent, '导入进度中断，请检查结果');
        assert.equal(h.nodes.batchFinalSummary.textContent, '');
        assert.equal(h.nodes.batchResultsContainer.style.display, 'block');
        assert.equal(h.nodes.batchResultsBody.children.length, 1);
        assert.equal(h.form.batchContent.value, 'token-a\ntoken-b');
        assert.equal(h.nodes.jsonImportFile.files[0], originalFile);
        assert.equal(h.button.disabled, false);
        assert.match(h.toasts.at(-1).message, /提前结束|完成状态/);
        assert.equal(h.toasts.at(-1).type, 'error');
        assert.equal(h.toasts.length, 1);
        assert.equal(h.timers.length, 0);
        assert.equal(h.form.resetCount || 0, 0);
        assert.equal(response.reader.released, true);
    });

    test(`${kind}: retains the normal partial-failure finish behavior`, async () => {
        const response = makeResponse([encoder.encode(JSON.stringify({ type: 'finish', total: 2, success_count: 1, failed_count: 1 }))]);
        const h = makeHarness({ response });

        await invoke(kind, h);

        assert.equal(h.nodes.batchProgressStage.textContent, '导入完成');
        assert.deepEqual(h.toasts, [{ message: '导入完成，成功 1 条，失败 1 条', type: 'warning' }]);
        assert.equal(h.form.resetCount || 0, 0);
        assert.equal(h.button.disabled, false);
    });

    test(`${kind}: reports malformed final JSON and rejected reads`, async () => {
        for (const chunks of [
            [],
            [encoder.encode('{"type":"start"')],
            [encoder.encode('not-json\n')],
            [new Error('socket closed')],
        ]) {
            const response = makeResponse(chunks);
            const h = makeHarness({ response });
            await invoke(kind, h);
            assert.equal(h.nodes.batchProgressStage.textContent, '导入进度中断，请检查结果');
            assert.equal(h.toasts.at(-1).type, 'error');
            assert.equal(h.button.disabled, false);
            assert.equal(h.toasts.length, 1);
            assert.equal(h.timers.length, 0);
            assert.equal(h.form.resetCount || 0, 0);
            assert.equal(response.reader.released, true);
        }
    });

    test(`${kind}: shows server error once without treating it as EOF`, async () => {
        const response = makeResponse([encoder.encode(JSON.stringify({ type: 'error', error: '服务器拒绝导入' }))]);
        const h = makeHarness({ response });

        await invoke(kind, h);

        assert.equal(h.nodes.batchProgressStage.textContent, '导入失败');
        assert.deepEqual(h.toasts, [{ message: '服务器拒绝导入', type: 'error' }]);
        assert.equal(h.button.disabled, false);
        assert.equal(response.reader.released, true);
    });

    test(`${kind}: reports a successful response without a readable body`, async () => {
        const h = makeHarness({ response: { ok: true } });
        await invoke(kind, h);
        assert.equal(h.nodes.batchProgressStage.textContent, '导入进度中断，请检查结果');
        assert.match(h.toasts.at(-1).message, /响应不完整|进度数据/);
        assert.equal(h.button.disabled, false);
    });

    test(`${kind}: terminal events settle without another read or contradictory toast`, async () => {
        for (const event of [
            { type: 'finish', total: 1, success_count: 1, failed_count: 0 },
            { type: 'error', error: '服务器拒绝导入' },
        ]) {
            const response = makeResponse([
                encoder.encode(JSON.stringify(event) + '\n'), new Error('read after terminal'),
            ]);
            const h = makeHarness({ response });
            await invoke(kind, h);
            assert.equal(h.toasts.length, 1);
            assert.equal(h.nodes.batchProgressStage.textContent, event.type === 'finish' ? '导入完成' : '导入失败');
            assert.equal(h.timers.length, event.type === 'finish' ? 1 : 0);
            assert.equal(h.button.disabled, false);
            assert.equal(response.reader.released, true);
        }
    });

    test(`${kind}: HTTP and fetch failures preserve input and restore buttons`, async () => {
        for (const networkError of [false, true]) {
            const h = makeHarness({ response: {
                ok: false, status: 401, text: async () => JSON.stringify({ error: '未登录' }),
            } });
            if (networkError) h.context.fetch = async () => { throw new Error('Failed to fetch'); };
            await invoke(kind, h);
            assert.equal(h.toasts.length, 1);
            assert.equal(h.toasts[0].type, 'error');
            assert.equal(h.timers.length, 0);
            assert.equal(h.form.resetCount || 0, 0);
            assert.equal(h.form.batchContent.value, 'token-a\ntoken-b');
            assert.equal(h.button.disabled, false);
        }
    });
}
