'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const root = path.join(__dirname, '..');

const source = fs.readFileSync(
    path.join(root, 'portal/static/js/home.js'),
    'utf8',
);

const template = fs.readFileSync(
    path.join(root, 'portal/templates/home.html'),
    'utf8',
);

class FakeElement {
    constructor(attributes = {}) {
        this.attributes = { ...attributes };
        this.classes = new Set(
            (attributes.class || '').split(/\s+/).filter(Boolean),
        );
        this.listeners = new Map();
        this.focused = false;

        this.classList = {
            contains: name => this.classes.has(name),
            add: (...names) => {
                names.forEach(name => this.classes.add(name));
            },
            remove: (...names) => {
                names.forEach(name => this.classes.delete(name));
            },
            toggle: (name, force) => {
                const enabled = force === undefined
                    ? !this.classes.has(name)
                    : Boolean(force);

                if (enabled) {
                    this.classes.add(name);
                } else {
                    this.classes.delete(name);
                }

                return enabled;
            },
        };
    }

    getAttribute(name) {
        return this.attributes[name] ?? null;
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }

    addEventListener(type, handler) {
        const handlers = this.listeners.get(type) || [];
        handlers.push(handler);
        this.listeners.set(type, handlers);
    }

    dispatch(type, event = {}) {
        for (const handler of this.listeners.get(type) || []) {
            handler(event);
        }
    }

    focus() {
        this.focused = true;
    }
}

function elementFromTemplate(id) {
    const tag = template.match(
        new RegExp(`<[^<>]*\\bid="${id}"[^<>]*>`),
    );

    assert.ok(tag, `Missing template element: ${id}`);

    const attributes = Object.fromEntries(
        Array.from(
            tag[0].matchAll(/([\w-]+)="([^"]*)"/g),
            match => [match[1], match[2]],
        ),
    );

    return new FakeElement(attributes);
}

function setup() {
    const ids = [
        'mobile-menu-btn',
        'mobile-menu',
        'menu-icon-open',
        'menu-icon-close',
        'mobile-request-demo-btn',
    ];

    const elements = Object.fromEntries(
        ids.map(id => [id, elementFromTemplate(id)]),
    );

    const demoTriggers = Array.from(
        template.matchAll(/<button\b[^<>]*\bdata-demo-modal-open(?=\s|>)[^<>]*>/g),
        ([tag]) => tag.includes('id="mobile-request-demo-btn"')
            ? elements['mobile-request-demo-btn']
            : new FakeElement(),
    );
    const headerDemoButton = demoTriggers.find(
        trigger => trigger !== elements['mobile-request-demo-btn'],
    );
    assert.ok(demoTriggers.includes(elements['mobile-request-demo-btn']));
    assert.ok(headerDemoButton, 'Missing header demo trigger');

    const link = new FakeElement();
    const document = new FakeElement();
    const desktopViewport = new FakeElement();

    document.getElementById = id => elements[id] || null;

    document.querySelectorAll = selector => {
        if (selector === '.mobile-nav-link') return [link];
        if (selector === '[data-demo-modal-open]') return demoTriggers;
        return [];
    };

    const context = vm.createContext({
        document,
        window: {
            matchMedia: query =>
                query === '(min-width: 768px)'
                    ? desktopViewport
                    : { matches: false },
        },
    });

    vm.runInContext(source, context);
    document.dispatch('DOMContentLoaded');

    return {
        button: elements['mobile-menu-btn'],
        menu: elements['mobile-menu'],
        openIcon: elements['menu-icon-open'],
        closeIcon: elements['menu-icon-close'],
        demoButton: elements['mobile-request-demo-btn'],
        headerDemoButton,
        document,
        desktopViewport,
        link,
    };
}

function assertMenuState(ui, expanded) {
    assert.equal(
        ui.button.getAttribute('aria-expanded'),
        String(expanded),
    );

    assert.equal(
        ui.button.getAttribute('aria-label'),
        expanded
            ? 'Close navigation menu'
            : 'Open navigation menu',
    );

    assert.equal(
        ui.menu.classList.contains('hidden'),
        !expanded,
    );

    assert.equal(
        ui.openIcon.classList.contains('hidden'),
        expanded,
    );

    assert.equal(
        ui.closeIcon.classList.contains('hidden'),
        !expanded,
    );

    assert.equal(
        ui.closeIcon.classList.contains('!hidden'),
        false,
    );
}

test('initial markup has consistent visibility and ARIA state', () => {
    const ui = setup();

    assert.equal(
        ui.button.getAttribute('aria-controls'),
        'mobile-menu',
    );

    assert.equal(ui.openIcon.getAttribute('aria-hidden'), 'true');
    assert.equal(ui.closeIcon.getAttribute('aria-hidden'), 'true');

    assertMenuState(ui, false);
});

test('opening and closing synchronizes icons and menu state', () => {
    const ui = setup();

    for (let i = 0; i < 3; i++) {
        ui.button.dispatch('click');
        assertMenuState(ui, true);

        ui.button.dispatch('click');
        assertMenuState(ui, false);
    }
});

test('Escape closes the menu and restores focus', () => {
    const ui = setup();

    ui.button.dispatch('click');
    ui.document.dispatch('keydown', { key: 'Escape' });

    assertMenuState(ui, false);
    assert.equal(ui.button.focused, true);
});

test('navigation links close the menu', () => {
    const ui = setup();

    ui.button.dispatch('click');
    ui.link.dispatch('click');

    assertMenuState(ui, false);
});

for (const [name, button] of [
    ['mobile', 'demoButton'],
    ['header', 'headerDemoButton'],
]) {
    test(`${name} Request a demo closes the menu without stealing focus on Escape`, () => {
        const ui = setup();

        ui.button.dispatch('click');
        assertMenuState(ui, true);
        ui[button].dispatch('click');
        assertMenuState(ui, false);

        ui.document.dispatch('keydown', { key: 'Escape' });
        assertMenuState(ui, false);
        assert.equal(ui.button.focused, false);
    });
}

test('switching to desktop resets the mobile menu', () => {
    const ui = setup();

    ui.button.dispatch('click');
    ui.desktopViewport.dispatch('change', { matches: true });

    assertMenuState(ui, false);
});
