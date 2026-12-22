const test = require('node:test');
const assert = require('node:assert');
const { isEven, clampMax } = require('./lib');

test('isEven', () => {
  assert.strictEqual(isEven(2), true);
  assert.strictEqual(isEven(3), false);
});

test('clampMax', () => {
  assert.strictEqual(clampMax(5, 3), 3);
  assert.strictEqual(clampMax(1, 3), 1);
});
