const BASE = '/api'

async function request(path, opts = {}) {
  const res = await fetch(`${BASE}${path}`, {
    headers: { 'Content-Type': 'application/json', ...opts.headers },
    ...opts,
  })
  if (!res.ok) {
    const text = await res.text().catch(() => '')
    throw new Error(`API ${res.status}: ${text}`)
  }
  return res.json()
}

export const api = {
  health: () => request('/health'),

  pollLog: ({ limit = 20 } = {}) => request(`/poll-log?limit=${limit}`),

  dashboard: () => request('/dashboard'),

  tanks: () => request('/tanks'),

  tank: (id) => request(`/tanks/${id}`),

  readings: (tankId, { from, to, limit = 500, points } = {}) => {
    const params = new URLSearchParams()
    if (from) params.set('from', from.toISOString())
    if (to) params.set('to', to.toISOString())
    params.set('limit', String(limit))
    if (points) params.set('points', String(points))
    return request(`/tanks/${tankId}/readings?${params}`)
  },

  prediction: (tankId) => request(`/tanks/${tankId}/prediction`),

  deliveries: (tankId) => request(`/tanks/${tankId}/deliveries`),

  confirmDelivery: (deliveryId, gallonsReceived, note) => request(`/deliveries/${deliveryId}`, {
    method: 'PUT',
    body: JSON.stringify({ gallons_received: gallonsReceived, note }),
  }),

  logManualDelivery: (tankId, { gallonsReceived, detectedAt, note }) =>
    request(`/tanks/${tankId}/deliveries`, {
      method: 'POST',
      body: JSON.stringify({
        gallons_received: gallonsReceived,
        detected_at: detectedAt ? new Date(detectedAt).toISOString() : undefined,
        note,
      }),
    }),

  consumption: (tankId, { limit = 15 } = {}) =>
    request(`/tanks/${tankId}/consumption?limit=${limit}`),

  stats: (tankId) => request(`/tanks/${tankId}/stats`),

  statsSummary: () => request('/stats/summary'),

  priceHistory: (tankId, { limit = 10 } = {}) => request(`/tanks/${tankId}/prices?limit=${limit}`),

  currentPrice: (tankId) => request(`/tanks/${tankId}/prices/current`).catch(e => {
    if (String(e.message).includes('404')) return null
    throw e
  }),

  addPrice: (tankId, body) => request(`/tanks/${tankId}/prices`, {
    method: 'POST',
    body: JSON.stringify(body),
  }),

  updatePrice: (priceId, body) => request(`/prices/${priceId}`, {
    method: 'PUT',
    body: JSON.stringify(body),
  }),

  deletePrice: (priceId) => request(`/prices/${priceId}`, { method: 'DELETE' }),

  bulkPricesMonth: () => request('/prices/bulk'),

  saveBulkPrices: (entries) => request('/prices/bulk', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ entries }),
  }),

  updateTank: (tankId, patch) => request(`/tanks/${tankId}`, {
    method: 'PUT',
    body: JSON.stringify(patch),
  }),

  alarms: (includeBaseline = true, limit = 100) =>
    request(`/alarms?include_baseline=${includeBaseline}&limit=${limit}`),

  ackAlarm: (id) => request(`/alarms/${id}/ack`, { method: 'POST' }),

  ackAllAlarms: () => request('/alarms/ack-all', { method: 'POST' }),

  alarmStatus: () => request('/alarms/status'),

  updateAlarmSettings: (patch) => request('/alarms/settings', {
    method: 'PUT',
    body: JSON.stringify(patch),
  }),

  alarmPollNow: () => request('/alarms/poll-now', { method: 'POST' }),

  settings: () => request('/settings'),

  updateSettings: (patch) => request('/settings', {
    method: 'PUT',
    body: JSON.stringify(patch),
  }),

  pollNow: () => request('/settings/poll-now', { method: 'POST' }),

  regenerateDeviceId: () => request('/settings/device-id/regenerate', { method: 'POST' }),

  testCommander: () => request('/settings/commander/test', { method: 'POST' }),

  checkForUpdatesNow: () => request('/settings/update/check-now', { method: 'POST' }),

  exportUrl: (tankId, year, month) =>
    `${BASE}/tanks/${tankId}/export?year=${year}&month=${month}`,

  exportAllUrl: (year, month) =>
    `${BASE}/export?year=${year}&month=${month}`,

  exportMonthlySummaryUrl: (year, month) =>
    `${BASE}/export/monthly-summary?year=${year}&month=${month}`,
}
