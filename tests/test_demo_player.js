'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(
    path.join(__dirname, '../portal/static/js/demo-player.js'),
    'utf8',
);

test('hero greeting follows the selected audio language', () => {
    const badge = {
        classList: {
            add() {},
            remove() {},
        },
        offsetWidth: 100,
    };

    const greeting = {
        textContent: 'Hello',
        lang: 'en',
        closest: () => badge,
    };

    const aiBadge = { hidden: true };

    class FakeAudio {
        constructor(url) {
            this.src = url;
            this.paused = true;
            this.currentTime = 0;
        }

        addEventListener() {}

        pause() {
            this.paused = true;
        }
    }

    const context = vm.createContext({
        Audio: FakeAudio,
        document: {
            getElementById(id) {
                if (id === 'hero-greeting') return greeting;
                if (id === 'hero-greeting-ai') return aiBadge;
                return null;
            },
            querySelectorAll: () => [],
            addEventListener() {},
        },
        console,
    });

    vm.runInContext(source, context);

    vm.runInContext(`
        setupDemo({
            languages: ['en', 'fr', 'es', 'de'].map(code => ({
                code,
                audio_url: '/audio/' + code + '.wav',
                segments: [],
            })),
        });
    `, context);

    for (const [code, expected] of [
        ['en', 'Hello'],
        ['fr', 'Bonjour'],
        ['es', 'Hola'],
        ['de', 'Hallo'],
        ['en', 'Hello'],
    ]) {
        vm.runInContext(
            'switchLang(' + JSON.stringify(code) + ')',
            context,
        );

        assert.equal(greeting.textContent, expected);
        assert.equal(greeting.lang, code);
        assert.equal(aiBadge.hidden, code === 'en');
    }
});