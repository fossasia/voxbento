const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const test = require('node:test');

for (const [operation, notice] of Object.entries({change: 'password_changed', set: 'password_set', remove: 'password_removed'})) {
  test(`${operation} preserves its success notice on the login redirect`, async () => {
    let submit;
    let redirect;
    const form = {
      dataset: {passwordForm: operation},
      reportValidity: () => true,
      querySelector: () => ({}),
      addEventListener: (event, handler) => { submit = handler; },
    };
    vm.runInNewContext(fs.readFileSync('portal/static/js/account.js', 'utf8'), {
      document: {
        querySelectorAll: (selector) => selector === 'form[data-password-form]' ? [form] : [],
        querySelector: () => null,
      },
      FormData: class { *[Symbol.iterator]() { yield ['password', 'new-password']; } },
      fetch: async () => ({ok: true}),
      window: {location: {assign: (url) => { redirect = url; }}},
    });
    await submit({preventDefault() {}});
    assert.equal(redirect, `/login?success=${notice}`);
  });
}
