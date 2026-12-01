const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const root = path.join(__dirname, '..');
const main = fs.readFileSync(path.join(root, 'app/static/js/main.js'), 'utf8');

function element(text = '', classes = []) {
    const state = new Set(classes);
    const listeners = {};
    const node = {
        innerText: text, style: {}, children: [], listeners,
        classList: {add: value => state.add(value), remove: value => state.delete(value), contains: value => state.has(value)},
        addEventListener(type, callback) { (listeners[type] ||= []).push(callback); },
        appendChild(child) { this.children.push(child); child.parentElement = this; },
        querySelector(selector) { return selector === 'input' ? this.children.find(child => child.tag === 'input') || null : null; },
        closest() { return null; },
        set innerHTML(value) { this.children = []; this.html = value; },
        get innerHTML() { return this.html || ''; },
        getBoundingClientRect() { return this.rect; },
    };
    return node;
}

function harness() {
    const menu = element('', ['dropdown-menu', 'dropdown-menu-floating']);
    const secondMenu = element('', ['dropdown-menu', 'dropdown-menu-floating']);
    const trigger = element();
    trigger.rect = {left: 850, right: 980, bottom: 50};
    const wrapper = element();
    wrapper.querySelector = () => trigger;
    menu.closest = () => wrapper;
    secondMenu.closest = () => wrapper;
    const headers = [element(''), element('邮箱'), element('<状态>'), element('操作')];
    const cells = headers.map(() => [element(), element()]);
    const table = {querySelectorAll(selector) {
        if (selector === 'thead th') return headers;
        return cells[Number(selector.match(/nth-child\((\d+)\)/)[1]) - 1];
    }};
    const events = {window: {}, document: {}};
    const listen = target => (name, callback) => (events[target][name] ||= []).push(callback);
    const document = {
        body: element(), documentElement: {classList: element().classList},
        querySelector: () => table,
        getElementById: id => id === 'columnToggleDropdown' ? menu : id === 'other' ? secondMenu : null,
        querySelectorAll: selector => [menu, secondMenu].filter(node => !selector.includes('.show') || node.classList.contains('show')),
        createElement(tag) { return Object.assign(element(), {tag}); },
        addEventListener: listen('document'),
    };
    const values = new Map();
    const context = vm.createContext({
        document, window: {innerWidth: 1000, addEventListener: listen('window')},
        localStorage: {getItem: key => values.get(key) || null, setItem: (key, value) => values.set(key, value)},
        requestAnimationFrame: callback => callback(), console, URL,
    });
    vm.runInContext(main, context);
    return {context, menu, secondMenu, trigger, headers, cells, values, events, document};
}

test('column controls restore preferences, change cells and keep page keys separate', () => {
    const h = harness();
    h.values.set('records_list_columns', '[1]');
    h.values.set('codes_list_columns', '[2]');
    h.context.initColumnToggler('.data-table', 'records_list_columns');
    assert.equal(h.headers[1].style.display, 'none');
    assert.ok(h.cells[1].every(cell => cell.style.display === 'none'));
    assert.equal(h.menu.children.length, 2); // Selection/action columns are not configurable.
    assert.equal(h.menu.children[1].children[1].textContent, '<状态>');
    const checkbox = h.menu.children[0].children[0];
    checkbox.checked = true;
    checkbox.listeners.change[0]();
    assert.equal(h.headers[1].style.display, '');
    assert.equal(h.values.get('records_list_columns'), '[]');
    assert.equal(h.values.get('codes_list_columns'), '[2]');
    h.context.initColumnToggler('.data-table', 'codes_list_columns');
    assert.equal(h.menu.children.length, 2);
    assert.equal(h.headers[2].style.display, 'none');
});

test('invalid or blocked preference storage does not break column controls', () => {
    const h = harness();
    for (const value of ['{bad', '{}', 'null']) {
        h.values.set('broken', value);
        assert.doesNotThrow(() => h.context.initColumnToggler('.data-table', 'broken'));
        assert.equal(h.headers[1].style.display, '');
    }
    h.context.localStorage.getItem = () => { throw new Error('disabled'); };
    h.context.localStorage.setItem = () => { throw new Error('disabled'); };
    h.context.initColumnToggler('.data-table', 'blocked');
    const checkbox = h.menu.children[0].children[0];
    checkbox.checked = false;
    assert.doesNotThrow(() => checkbox.listeners.change[0]());
    assert.equal(h.headers[1].style.display, 'none');
});

test('dropdowns mount once, stay anchored on resize/scroll and close outside', () => {
    const h = harness();
    h.context.initFloatingDropdowns();
    h.context.initFloatingDropdowns();
    assert.equal(h.document.body.children.length, 2);
    assert.equal(h.events.window.resize.length, 1);
    assert.equal(h.events.window.scroll.length, 1);
    assert.equal(h.events.document.click.length, 1);
    h.context.toggleDropdown('columnToggleDropdown', h.trigger);
    assert.ok(h.menu.classList.contains('show'));
    assert.equal(h.menu.style.top, '58px');
    assert.equal(h.menu.style.left, '720px');
    h.trigger.rect = {left: 5, right: 100, bottom: 80};
    h.events.window.scroll[0]();
    assert.equal(h.menu.style.top, '88px');
    assert.equal(h.menu.style.left, '16px');
    h.context.window.innerWidth = 240;
    h.events.window.resize[0]();
    assert.equal(h.menu.style.width, '208px');
    h.events.document.click[0]({target: {closest: () => h.menu}});
    assert.ok(h.menu.classList.contains('show'));
    h.context.toggleDropdown('other', h.trigger);
    assert.equal(h.menu.classList.contains('show'), false);
    assert.ok(h.secondMenu.classList.contains('show'));
    h.events.document.click[0]({target: {closest: () => null}});
    assert.equal(h.secondMenu.classList.contains('show'), false);
});

test('admin table pages use public controls without redefining them', () => {
    for (const [template, key] of [['index.html', 'team'], ['records/index.html', 'records'], ['codes/index.html', 'codes']]) {
        const html = fs.readFileSync(path.join(root, 'app/templates/admin', template), 'utf8');
        assert.ok(html.includes(`initColumnToggler('.data-table', '${key}_list_columns')`));
        assert.doesNotMatch(html, /function (?:initColumnToggler|toggleDropdown|positionFloatingDropdown|prepareFloatingDropdowns|closeAllDropdowns|changePerPage)\(/);
    }
});

test('changing page size resets page while preserving filters', () => {
    const h = harness();
    h.context.window.location = {href: 'https://example.test/admin/records?email=some%40example.com&page=3&per_page=20'};
    h.context.changePerPage(50);
    const url = new URL(h.context.window.location.href);
    assert.equal(url.searchParams.get('page'), '1');
    assert.equal(url.searchParams.get('per_page'), '50');
    assert.equal(url.searchParams.get('email'), 'some@example.com');
});
