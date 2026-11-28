/* Copyright 2026 LabRat contributors. SPDX-License-Identifier: Apache-2.0 */
/** Run with `node tests/js/server-clock.mjs`; no browser or network required.
 *
 * Reading ages are measured on the server's clock, so a viewer whose clock
 * runs fast never sees fresh readings as stale.
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const read = file => fs.readFileSync(new URL(`../../src/labrat/static/js/${file}`, import.meta.url), 'utf8');

// The clock helpers alone: main.js also binds page menus at load.
const main = read('main.js');
const start = main.indexOf('let labratClockOffset');
const end = main.indexOf('/**', main.indexOf('function labratNoteServerClock'));
const clock = vm.createContext({ Date, Number });
vm.runInContext(main.slice(start, end) + '\nthis.offset = () => labratClockOffset;', clock);
const reply = date => ({ headers: { get: name => (name === 'Date' ? date : null) } });

// A viewer 40 s fast: the server's Date header reads 40 s behind the browser.
const sent = Date.now();
clock.labratNoteServerClock(reply(new Date(sent - 40000).toUTCString()), sent);
const offset = clock.offset();
assert.ok(offset < -38000 && offset > -42000, `offset ${offset} is about -40 s`);
assert.ok(Math.abs(clock.labratServerNow() - (Date.now() - 40000)) < 2000, 'server time is about 40 s behind');
// No usable header leaves the last offset alone.
clock.labratNoteServerClock(reply(null), Date.now());
clock.labratNoteServerClock(reply('not a date'), Date.now());
assert.equal(clock.offset(), offset);

// Observations: a WAN reading 100 s old by the server's clock is fresh, though
// the fast viewer's own clock would make it 140 s old (over the 120 s limit).
const context = vm.createContext({
    labratServerNow: () => Date.now() - 40000,
    document: { getElementById: () => null, querySelector: () => null },
    window: {}, location: { href: 'http://localhost/observations' }, URL,
});
for (const file of ['wan.js', 'observations.js']) vm.runInContext(read(file), context);
const stale = age => vm.runInContext(`
    var monitor = new ObservationConsole();
    monitor.data = {sources: [], links: [], nodes: []};
    monitor.gateways = [{name: 'Edge', wan: {sampled_at: new Date(labratServerNow() - ${age}).toISOString(),
        uplinks: [{enabled: true, up: true, active: true}]}}];
    monitor.warnings().some(row => row.title === 'WAN reading stale');
`, context);
assert.equal(stale(100000), false, 'fresh by the server clock');
assert.equal(stale(130000), true, 'stale by the server clock');
console.log('Server clock checks passed.');
