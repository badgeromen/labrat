/* Copyright 2026 LabRat contributors. SPDX-License-Identifier: Apache-2.0 */
/** Run with `node tests/js/sensors.mjs`; no browser or network required.
 *
 * node_exporter readings: one condition rule for every view, per-collector
 * currency, and per-sensor ignores (planning/specs/node-exporter.md).
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const read = file => fs.readFileSync(new URL(`../../src/labrat/static/js/${file}`, import.meta.url), 'utf8');
const NOW = Date.parse('2026-01-01T12:00:00Z');
const context = vm.createContext({
    labratServerNow: () => NOW,
    document: { getElementById: () => null, querySelector: () => null },
    window: {}, location: { href: 'http://localhost/observations' }, URL,
});
for (const file of ['sensors.js', 'wan.js', 'observations.js']) vm.runInContext(read(file), context);
const evaluate = code => vm.runInContext(code, context);

const at = seconds => new Date(NOW - seconds * 1000).toISOString();
context.reading = (key, value, max, crit, extra = {}) => ({ key, chip: key.split('/')[0], chip_name: 'coretemp', sensor: key.split('/')[1],
    label: key, display: key, kind: 'temp', value, max, crit, ...extra });
context.view = (hwmon, zones = [], { hwmonAt = 10, zonesAt = 10, hwmonUp = true } = {}) => ({
    mode: 'standalone', source_id: 7, source: 'node_exporter:lab', device_remote_id: 'http://m:9100/metrics', host: 'm',
    cadence_seconds: 20, cpu: null,
    collectors: {
        hwmon: { sampled_at: at(hwmonAt), available: hwmonUp, error: hwmonUp ? null : 'hwmon not collected', readings: hwmon },
        thermal_zone: { sampled_at: at(zonesAt), available: true, error: null, readings: zones },
    },
});

// Severity: at or past the limit counts; crit wins; no limits, no condition; fans never raise.
assert.equal(evaluate(`sensorSeverity(reading('c/t1', 80, 80, 100))`), 'warning');
assert.equal(evaluate(`sensorSeverity(reading('c/t1', 79.9, 80, 100))`), null);
assert.equal(evaluate(`sensorSeverity(reading('c/t1', 100, 80, 100))`), 'alarm');
assert.equal(evaluate(`sensorSeverity(reading('c/t1', 120, null, null))`), null);
assert.equal(evaluate(`sensorSeverity(reading('c/f1', 9000, 1, 1, {kind: 'fan'}))`), null);

// Currency: 3 cadences, at least 90 s.
assert.equal(evaluate(`sensorBlockCurrent({available: true, sampled_at: '${at(89)}'}, 20)`), true);
assert.equal(evaluate(`sensorBlockCurrent({available: true, sampled_at: '${at(91)}'}, 20)`), false);
assert.equal(evaluate(`sensorBlockCurrent({available: true, sampled_at: '${at(179)}'}, 60)`), true);
assert.equal(evaluate(`sensorBlockCurrent({available: false, sampled_at: '${at(1)}'}, 20)`), false);

// Thermal zones only when hwmon has no temperature at all.
assert.equal(evaluate(`sensorReadings(view([reading('c/t1', 50, 80, 100)], [reading('thermal_zone/0', 90, 80, 100)])).length`), 1);
assert.equal(evaluate(`sensorReadings(view([], [reading('thermal_zone/0', 50, null, null)]))[0].collector`), 'thermal_zone');

// A partial read: a fresh thermal-zone block never makes old hwmon readings raise.
evaluate(`var partial = {name: 'Box', sensors: [view([reading('c/t1', 101, 80, 100)], [reading('thermal_zone/1', 47, null, null)],
    {hwmonAt: 600, hwmonUp: false, zonesAt: 5})]};`);
assert.equal(evaluate('sensorAlerts(partial).length'), 0);
evaluate(`partial.sensors[0].cpu = {collector: 'hwmon', reading: partial.sensors[0].collectors.hwmon.readings[0]};`);
assert.deepEqual(JSON.parse(evaluate('JSON.stringify(sensorCpu(partial))')).current, false, 'old CPU reading is not current');
assert.equal(evaluate('sensorCpu(partial).severity'), null, 'and colours nothing');

// Crossing max, then crit, then recovering; one ignore per sensor.
evaluate(`var hot = {name: 'Box', sensors: [view([reading('c/t1', 85, 80, 100), reading('c/t2', 85, 80, 100)])]};`);
assert.deepEqual(JSON.parse(evaluate('JSON.stringify(sensorAlerts(hot).map(a => [a.severity, a.target.item]))')),
    [['warning', 'c/t1'], ['warning', 'c/t2']]);
assert.deepEqual(JSON.parse(evaluate('JSON.stringify(sensorAlerts(hot)[0].target)')),
    { condition: 'sensor-warning', source_id: 7, device_remote_id: 'http://m:9100/metrics', item: 'c/t1' });
evaluate(`hot.sensors[0].collectors.hwmon.readings[0].value = 100;`);
assert.equal(evaluate('sensorAlerts(hot)[0].severity'), 'alarm');
evaluate(`hot.sensors[0].collectors.hwmon.readings[0].value = 60; hot.sensors[0].collectors.hwmon.readings[1].value = 60;`);
assert.equal(evaluate('sensorAlerts(hot).length'), 0);

// The Watchlist raises the same rows and honours per-sensor ignores.
evaluate(`
    hot.sensors[0].collectors.hwmon.readings[0].value = 100; hot.sensors[0].collectors.hwmon.readings[1].value = 85;
    var monitor = new ObservationConsole();
    monitor.room = '';
    monitor.data = {sources: [], links: [], nodes: [{id: 'device:1', name: 'Box', category: 'server', placement: null, ports: [],
        observations: [{status: 'online', last_seen_at: new Date(${NOW}).toISOString()}], sensors: hot.sensors}]};
    monitor.gateways = [];
`);
assert.deepEqual(JSON.parse(evaluate('JSON.stringify(monitor.warnings().map(row => [row.severity, row.title]))')),
    [['alarm', 'Overheating'], ['warning', 'Running hot']]);
evaluate(`monitor.ignores = [{id: 1, target: sensorAlerts(hot)[0].target}];`);
assert.deepEqual(JSON.parse(evaluate('JSON.stringify(monitor.warnings().map(row => row.title))')), ['Running hot'],
    'ignoring one sensor leaves the other');
// A current CPU reading from any source beats a last-known one from another.
evaluate(`var mixed = {sensors: [view([reading('c/t1', 40, 80, 100)], [], {hwmonAt: 600, hwmonUp: false}),
    view([reading('c/t1', 95, 80, 100)])]};
    mixed.sensors[0].cpu = {collector: 'hwmon', reading: mixed.sensors[0].collectors.hwmon.readings[0]};
    mixed.sensors[1].cpu = {collector: 'hwmon', reading: mixed.sensors[1].collectors.hwmon.readings[0]};`);
assert.deepEqual(JSON.parse(evaluate('JSON.stringify([sensorCpu(mixed).reading.value, sensorCpu(mixed).current])')), [95, true]);
// Empty versus not read, and when a last-known reading was taken.
assert.equal(evaluate(`sensorEmptyText(view([], [], {hwmonUp: true}))`), 'No sensors reported.');
assert.equal(evaluate(`sensorEmptyText({collectors: {hwmon: {available: false, error: 'timeout', readings: []}}})`), 'Not read: timeout.');
assert.equal(evaluate(`sensorEmptyText({collectors: {}})`), 'Not read yet.');
assert.equal(evaluate(`sensorReadAgo('${at(420)}')`), 'read 7 min ago');
assert.equal(evaluate(`sensorReadings(partial.sensors[0]).find(row => row.collector === 'hwmon').sampledAt`), at(600));
console.log('Sensor condition checks passed.');
