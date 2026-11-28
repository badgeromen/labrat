/* Copyright 2026 LabRat contributors. SPDX-License-Identifier: Apache-2.0 */
/**
 * Machine temperatures and fans from node_exporter (planning/specs/node-exporter.md).
 *
 * One condition rule for every view (Watchlist, equipment, Cluster, drawers):
 * a current temperature at or past its hardware `crit` is an alarm, at or past
 * `max` a warning; readings without limits, fans, and stale or unavailable
 * readings never raise. A node's `sensors` come from /api/v1/topology or
 * /api/v1/cluster (labrat/exporter_targets.py). Load this before the page script.
 *
 * Used by: Home, Observations, Discovery, Equipment and Diagram, Discovery clients, Cluster, Floor plan, Widgets.
 */

/** A collector's readings count as current for this many cadences, and at least this long. */
const SENSOR_CURRENT_CADENCES = 3;
const SENSOR_MIN_CURRENT_MILLISECONDS = 90000;

/**
 * Whether one collector block is current.
 * @param {object} block - `{sampled_at, available, readings}`.
 * @param {number} cadenceSeconds - The target's effective cadence.
 * @param {number} now - Epoch milliseconds on the server's clock.
 * @returns {boolean} Available and read recently enough.
 */
function sensorBlockCurrent(block, cadenceSeconds, now = labratServerNow()) {
    if (!block || !block.available || !block.sampled_at) return false;
    const age = now - Date.parse(block.sampled_at);
    const window = Math.max(SENSOR_MIN_CURRENT_MILLISECONDS, SENSOR_CURRENT_CADENCES * (Number(cadenceSeconds) || 0) * 1000);
    return Number.isFinite(age) && age >= -5000 && age <= window;
}

/**
 * The readings one target contributes: hwmon temperatures and fans, or its
 * thermal zones when hwmon has no temperature at all.
 * @param {object} view - One `sensors` entry.
 * @param {number} now - Epoch milliseconds on the server's clock.
 * @returns {Array<{reading: object, collector: string, current: boolean, sampledAt: (string|null), error: (string|null)}>}
 *     Readings with their currency, when their collector last read them, and its last error.
 */
function sensorReadings(view, now = labratServerNow()) {
    const blocks = view.collectors || {};
    const hwmon = blocks.hwmon?.readings || [];
    const useZones = !hwmon.some(item => item.kind === "temp");
    const rows = [];
    for (const [collector, block] of Object.entries(blocks)) {
        if (collector === "thermal_zone" && !useZones) continue;
        const current = sensorBlockCurrent(block, view.cadence_seconds, now);
        for (const reading of block?.readings || []) {
            rows.push({ reading, collector, current, sampledAt: block?.sampled_at || null, error: block?.error || null });
        }
    }
    return rows;
}

/**
 * The condition a reading raises, ignoring currency.
 * @param {object} reading - A stored reading.
 * @returns {"alarm"|"warning"|null} By its own hardware limits.
 */
function sensorSeverity(reading) {
    if (!reading || reading.kind !== "temp" || typeof reading.value !== "number") return null;
    if (typeof reading.crit === "number" && reading.value >= reading.crit) return "alarm";
    if (typeof reading.max === "number" && reading.value >= reading.max) return "warning";
    return null;
}

/**
 * Every condition a machine's current readings raise, with the ignore target
 * each one uses (one sensor ignored leaves the others).
 * @param {object} node - A topology or cluster node with `sensors`.
 * @param {number} now - Epoch milliseconds on the server's clock.
 * @returns {Array<object>} `{severity, reading, view, target}` rows, alarms first.
 */
function sensorAlerts(node, now = labratServerNow()) {
    const alerts = [];
    for (const view of node?.sensors || []) {
        for (const { reading, current } of sensorReadings(view, now)) {
            const severity = current ? sensorSeverity(reading) : null;
            if (!severity) continue;
            alerts.push({
                severity, reading, view,
                target: {
                    condition: severity === "alarm" ? "sensor-alarm" : "sensor-warning",
                    source_id: view.source_id, device_remote_id: view.device_remote_id, item: reading.key,
                },
            });
        }
    }
    return alerts.sort((a, b) => (a.severity === "alarm" ? 0 : 1) - (b.severity === "alarm" ? 0 : 1));
}

/**
 * The CPU temperature to show for a machine: the first current reading with CPU evidence,
 * else the first last-known one.
 * @param {object} node - A node with `sensors`.
 * @param {number} now - Epoch milliseconds on the server's clock.
 * @returns {{reading: object, current: boolean, severity: (string|null)}|null} Or null without CPU evidence.
 */
function sensorCpu(node, now = labratServerNow()) {
    let fallback = null;
    for (const view of node?.sensors || []) {
        if (!view.cpu?.reading) continue;
        const current = sensorBlockCurrent(view.collectors?.[view.cpu.collector], view.cadence_seconds, now);
        const found = { reading: view.cpu.reading, current, severity: current ? sensorSeverity(view.cpu.reading) : null };
        // A current reading from any source beats a last-known one.
        if (current) return found;
        fallback = fallback || found;
    }
    return fallback;
}

/**
 * Format a reading's value with its unit.
 * @param {object} reading - A stored reading.
 * @returns {string} Such as "58 °C" or "1022 rpm".
 */
function sensorValueText(reading) {
    if (typeof reading?.value !== "number") return "—";
    return reading.kind === "fan" ? `${Math.round(reading.value)} rpm` : `${Math.round(reading.value)} °C`;
}

/**
 * Why a target shows no readings: a successful read with none, or no
 * successful read (with its last error), so a failure never looks empty.
 * @param {object} view - One `sensors` entry.
 * @returns {string} A short sentence for the Sensors views.
 */
function sensorEmptyText(view) {
    const blocks = Object.values(view?.collectors || {}).filter(Boolean);
    if (blocks.some(block => block.available)) return "No sensors reported.";
    const error = blocks.map(block => block.error).find(Boolean);
    return error ? `Not read: ${error}.` : "Not read yet.";
}

/**
 * When a last-known reading was taken, for rows that are no longer current.
 * @param {string|null} sampledAt - The collector's read time.
 * @param {number} now - Epoch milliseconds on the server's clock.
 * @returns {string} Such as "read 7 min ago", or "never read".
 */
function sensorReadAgo(sampledAt, now = labratServerNow()) {
    const age = now - Date.parse(sampledAt || "");
    if (!Number.isFinite(age)) return "never read";
    const minutes = Math.max(0, Math.round(age / 60000));
    if (minutes < 1) return "read just now";
    if (minutes < 120) return `read ${minutes} min ago`;
    return `read ${Math.round(minutes / 60)} h ago`;
}
