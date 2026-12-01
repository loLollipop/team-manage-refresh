const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const MAIN_JS = fs.readFileSync(path.join(__dirname, '..', 'app', 'static', 'js', 'main.js'), 'utf8');

function button() {
    const listeners = {};
    return {
        addEventListener(type, listener) { listeners[type] = listener; },
        click() { listeners.click(); },
    };
}

function tableBody() {
    let html = '';
    const buttons = { delete: [], revoke: [] };
    return {
        get innerHTML() { return html; },
        set innerHTML(value) {
            html = value;
            buttons.delete = Array.from(String(value).matchAll(/data-member-action="delete"/g), button);
            buttons.revoke = Array.from(String(value).matchAll(/data-member-action="revoke"/g), button);
        },
        querySelectorAll(selector) {
            if (selector.includes('delete')) return buttons.delete;
            if (selector.includes('revoke')) return buttons.revoke;
            return [];
        },
        buttons,
    };
}

function makeHarness(members) {
    const joined = tableBody();
    const invited = tableBody();
    const nodes = {
        modalJoinedMembersTableBody: joined,
        modalInvitedMembersTableBody: invited,
    };
    const document = {
        body: { dataset: {} },
        documentElement: { classList: { add() {}, remove() {} } },
        getElementById(id) { return nodes[id] || null; },
        querySelector() { return null; },
        querySelectorAll() { return []; },
        addEventListener() {},
        createElement() { return {}; },
    };
    const context = {
        document,
        window: { location: { pathname: '/admin/teams', reload() {} } },
        fetch: async () => ({ ok: true, json: async () => ({ members }) }),
        console: { error() {}, warn() {}, log() {} },
        confirm: () => true,
        localStorage: { getItem() { return null; }, setItem() {} },
        setTimeout() {},
        clearTimeout() {},
        URL: { createObjectURL() { return ''; }, revokeObjectURL() {} },
        Blob,
        navigator: {},
    };
    context.window.window = context.window;
    vm.createContext(context);
    vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'app/static/js/common.js'), 'utf8'), context);
    vm.runInContext(MAIN_JS, context, { filename: 'main.js' });
    return { context, joined, invited };
}

test('member modal escapes hostile values and never emits inline JavaScript', async () => {
    const injection = "o'connor@\"example.test</td><script>pwned()</script>` ${evil}";
    const h = makeHarness([
        { status: 'joined', role: 'member', user_id: "u'1</button><script>", email: injection, added_at: '2026-01-02T03:04:00Z' },
        { status: 'invited', role: 'member', email: injection, added_at: '2026-01-02T03:04:00Z' },
    ]);

    await h.context.loadModalMemberList("team'`</button><script>");

    assert.match(h.joined.innerHTML, /o&#039;connor@&quot;example\.test&lt;\/td&gt;&lt;script&gt;pwned\(\)&lt;\/script&gt;` \$\{evil\}/);
    assert.match(h.invited.innerHTML, /o&#039;connor@&quot;example\.test&lt;\/td&gt;&lt;script&gt;pwned\(\)&lt;\/script&gt;` \$\{evil\}/);
    assert.doesNotMatch(h.joined.innerHTML + h.invited.innerHTML, /onclick\s*=|deleteMember\(|revokeInvite\(|u'1|team'|<script>/);
});

test('member modal actions use exact values and modal refresh does not duplicate listeners', async () => {
    const h = makeHarness([
        { status: 'joined', role: 'account-owner', user_id: 'owner', email: 'owner@example.test', added_at: '2026-01-02T03:04:00Z' },
        { status: 'joined', role: 'member', user_id: "member'42", email: "o'connor@example.test", added_at: '2026-01-02T03:04:00Z' },
        { status: 'invited', role: 'member', email: "invitee'42@example.test", added_at: '2026-01-02T03:04:00Z' },
    ]);
    const deletes = [];
    const revokes = [];
    h.context.deleteMember = (...args) => deletes.push(args);
    h.context.revokeInvite = (...args) => revokes.push(args);

    await h.context.loadModalMemberList('team-42');
    assert.match(h.joined.innerHTML, /不可删除/);
    assert.equal(h.joined.buttons.delete.length, 1);
    assert.equal(h.invited.buttons.revoke.length, 1);
    h.joined.buttons.delete[0].click();
    h.invited.buttons.revoke[0].click();
    assert.deepEqual(deletes, [['team-42', "member'42", "o'connor@example.test", true]]);
    assert.deepEqual(revokes, [['team-42', "invitee'42@example.test", true]]);

    await h.context.loadModalMemberList('team-42');
    h.joined.buttons.delete[0].click();
    h.invited.buttons.revoke[0].click();
    assert.equal(deletes.length, 2);
    assert.equal(revokes.length, 2);
});
