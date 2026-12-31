'use strict';

const { add, sub, clamp } = require('./tiny');

test('add', () => {
  expect(add(1, 2)).toBe(3);
});

test('sub', () => {
  expect(sub(5, 3)).toBe(2);
});

test('clamp inside', () => {
  expect(clamp(5, 0, 10)).toBe(5);
});

test('clamp outside', () => {
  expect(clamp(-1, 0, 10)).toBe(0);
  expect(clamp(11, 0, 10)).toBe(10);
});
