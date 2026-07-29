/*
 * nuxt_decode.js  --  Helper for lcsc_bom_pricer.py
 *
 * LCSC category / search pages render their product data into a minified
 * `window.__NUXT__=(function(a,b,...){return {...}}(...))` IIFE.  That payload
 * uses single-letter variable references for repeated values, so it cannot be
 * parsed as JSON directly -- it has to be *evaluated* by a JS engine.
 *
 * This script reads the raw HTML of an LCSC page (path passed as argv[2], or on
 * stdin), evaluates the __NUXT__ payload in a throwaway context, walks the
 * resulting object to find the array of product records, and prints that array
 * as clean JSON to stdout.  Python then consumes it.
 *
 * Usage:   node nuxt_decode.js page.html      > products.json
 *          cat page.html | node nuxt_decode.js > products.json
 */
'use strict';

const fs = require('fs');

function readInput() {
  const arg = process.argv[2];
  if (arg && arg !== '-') return fs.readFileSync(arg, 'utf8');
  return fs.readFileSync(0, 'utf8'); // stdin
}

function extractNuxtExpression(html) {
  const marker = 'window.__NUXT__=';
  const at = html.indexOf(marker);
  if (at === -1) return null;
  const start = at + marker.length;
  const end = html.indexOf('</script>', start);
  let expr = html.slice(start, end === -1 ? undefined : end).trim();
  if (expr.endsWith(';')) expr = expr.slice(0, -1);
  return expr;
}

// Depth-first search for the first array whose elements look like LCSC products.
function findProductArray(node) {
  if (Array.isArray(node)) {
    if (node.length && node[0] && typeof node[0] === 'object' &&
        (node[0].productCode || node[0].productModel)) {
      return node;
    }
    for (const el of node) {
      const found = findProductArray(el);
      if (found) return found;
    }
  } else if (node && typeof node === 'object') {
    for (const key of Object.keys(node)) {
      const found = findProductArray(node[key]);
      if (found) return found;
    }
  }
  return null;
}

function main() {
  const html = readInput();
  const expr = extractNuxtExpression(html);
  if (!expr) {
    process.stdout.write('[]');
    return;
  }
  let data;
  try {
    // The payload is a self-contained IIFE of plain data -- no I/O, no globals.
    data = eval('(' + expr + ')'); // eslint-disable-line no-eval
  } catch (e) {
    process.stderr.write('nuxt_decode: eval failed: ' + e.message + '\n');
    process.stdout.write('[]');
    return;
  }
  const products = findProductArray(data) || [];
  process.stdout.write(JSON.stringify(products));
}

main();
