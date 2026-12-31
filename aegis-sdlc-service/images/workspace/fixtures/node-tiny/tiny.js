'use strict';

function add(a, b) {
  return a + b;
}

function sub(a, b) {
  return a - b;
}

function clamp(value, low, high) {
  return Math.max(low, Math.min(value, high));
}

module.exports = { add, sub, clamp };
