import React, { useEffect, useRef, useState } from 'react'
import { api } from '../api/client.js'

// Admin -> Devices: ESP32 edge boards that read a station's TLS console over
// serial and phone home (cloud-api routers/devices.py, firmware/esp32/).
// Provision a board (token shown once), assign it to a station, push config
// (poll interval, WiFi, commands), request an OTA check / reboot, and
// publish firmware through the dev -> pilot -> stable channels.
// Diagnostics (firmware 0.2.0+): Poll now / Serial scan with fast check-in,
// per-poll error codes, UART line errors, hex + ASCII view of raw bytes.

const CHANNELS = ['dev', 'pilot', 'stable']
const BAUDS = [1200, 2400, 4800, 9600, 19200]
const FORMATS = ['8N1', '7E1', '7O1']
// Same wording as the firmware (serial_diag.cpp), for readings whose message
// was truncated or for scan rows that only carry the code.
const ERROR_HINTS = {
  ok: 'OK',
  no_data: 'No data from console. Check DB9: crossover (2/3), right port, MAX3232 output level, handshake lines.',
  line_noise: 'Line activity but no valid bytes. Likely baud/format mismatch or weak RS-232 levels.',
  loopback: 'Heard our own command echoed (2-3 loopback jumper or shorted cable). ESP32 and MAX3232 path is OK.',
  garbled: 'Data received with framing errors. Check baud/format and RS-232 levels.',
  no_etx: 'Response ended without ETX (partial or truncated).',
}
const CODE_COLOR = { ok: '#86efac', loopback: '#fde68a', no_etx: '#fdba74' }

const card = { background: 'var(--brand-surface-2, #161b27)', border: '1px solid var(--brand-border-soft, #1e2130)', borderRadius: 14, padding: 18, marginBottom: 16 }
const inputStyle = {
  background: 'var(--brand-bg, #0f1117)', border: '1px solid var(--brand-border, #2d3348)', borderRadius: 8,
  padding: '8px 10px', color: 'var(--brand-text, #e2e8f0)', fontSize: 13, outline: 'none',
}
const btn = { background: '#3b82f6', border: 'none', borderRadius: 8, padding: '8px 14px', color: '#fff', fontSize: 13, fontWeight: 600, cursor: 'pointer' }
const btnGhost = { background: 'transparent', border: '1px solid var(--brand-border, #2d3348)', borderRadius: 8, padding: '6px 10px', color: 'var(--brand-text-dim, #94a3b8)', fontSize: 12, cursor: 'pointer' }
const th = { padding: '8px 10px', fontWeight: 600, color: 'var(--brand-text-dimmer, #64748b)', textAlign: 'left', fontSize: 11 }
const td = { padding: '8px 10px', fontSize: 12, verticalAlign: 'top' }
const mono = { fontFamily: 'monospace', fontSize: 12 }

function ago(iso) {
  if (!iso) return 'never'
  const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000)
  if (s < 90) return `${Math.round(s)}s ago`
  if (s < 5400) return `${Math.round(s / 60)}m ago`
  if (s < 129600) return `${Math.round(s / 3600)}h ago`
  return `${Math.round(s / 86400)}d ago`
}

function online(d) {
  if (!d.last_seen_at) return false
  const limit = Math.max(15 * 60, 3 * (d.config?.upload_interval_s || 60)) * 1000
  return Date.now() - new Date(d.last_seen_at).getTime() < limit
}

export default function EdgeDevicesTab() {
  const [devices, setDevices] = useState(null)
  const [stations, setStations] = useState([])
  const [firmware, setFirmware] = useState([])
  const [error, setError] = useState(null)
  const [secret, setSecret] = useState(null)   // { device_id, token } shown once
  const [form, setForm] = useState({ name: '', station_id: '', channel: 'pilot' })
  const [openId, setOpenId] = useState(null)

  const load = () => {
    api.admin.devices().then(setDevices).catch(e => setError(e.message))
    api.admin.stations().then(setStations).catch(() => {})
    api.admin.firmware().then(setFirmware).catch(() => {})
  }
  useEffect(() => {
    load()
    const t = setInterval(load, 30_000)
    return () => clearInterval(t)
  }, [])

  const create = async (e) => {
    e.preventDefault(); setError(null)
    try {
      const r = await api.admin.createDevice({
        name: form.name || null, channel: form.channel,
        station_id: form.station_id ? Number(form.station_id) : null,
      })
      setSecret({ device_id: r.device.device_id, token: r.token })
      setForm({ name: '', station_id: '', channel: 'pilot' })
      load()
    } catch (e) { setError(e.message) }
  }

  const act = async (fn) => {
    setError(null)
    try { await fn(); load() } catch (e) { setError(e.message) }
  }

  return (
    <div>
      {error && <div style={{ ...card, borderColor: '#7f1d1d', color: '#fca5a5' }}>{error}</div>}

      <div style={card}>
        <div style={{ fontWeight: 700, marginBottom: 4 }}>Provision an edge device</div>
        <div style={{ fontSize: 12, color: 'var(--brand-text-dim, #94a3b8)', marginBottom: 12 }}>
          Creates the device ID and token you type into the board's setup page (hotspot <code>TLS-Setup-xxxx</code>)
          or over USB serial. For a side-by-side pilot next to an existing PC, assign it to a separate shadow
          station so the two data sources can be compared.
        </div>
        <form onSubmit={create} style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
          <input placeholder="Name (e.g. Gardena pilot)" value={form.name} onChange={e => setForm({ ...form, name: e.target.value })} style={{ ...inputStyle, minWidth: 220 }} />
          <select value={form.station_id} onChange={e => setForm({ ...form, station_id: e.target.value })} style={inputStyle}>
            <option value="">No station yet</option>
            {stations.map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
          </select>
          <select value={form.channel} onChange={e => setForm({ ...form, channel: e.target.value })} style={inputStyle}>
            {CHANNELS.map(c => <option key={c} value={c}>{c}</option>)}
          </select>
          <button type="submit" style={btn}>Create device</button>
        </form>
      </div>

      {secret && (
        <div style={{ ...card, border: '1px solid #3b82f6', background: '#0f1c33' }}>
          <div style={{ fontWeight: 700, marginBottom: 8, color: 'var(--brand-link, #93c5fd)' }}>Device token: shown once, copy it now</div>
          <div style={{ fontSize: 12, marginBottom: 6 }}>Cloud URL: <code style={mono}>{window.location.origin}</code></div>
          <div style={{ fontSize: 12, marginBottom: 6 }}>Device ID: <code style={mono}>{secret.device_id}</code></div>
          <div style={{ fontSize: 12, marginBottom: 10, wordBreak: 'break-all' }}>Token: <code style={mono}>{secret.token}</code></div>
          <div style={{ fontSize: 11, color: 'var(--brand-text-dim, #94a3b8)', marginBottom: 8 }}>
            USB serial shortcut: <code style={mono}>cloud {window.location.origin} {secret.device_id} {secret.token}</code>
          </div>
          <button onClick={() => setSecret(null)} style={btnGhost}>Dismiss</button>
        </div>
      )}

      <div style={card}>
        <div style={{ fontWeight: 700, marginBottom: 10 }}>Devices</div>
        <div style={{ overflowX: 'auto' }}>
          <table style={{ width: '100%', borderCollapse: 'collapse', minWidth: 860 }}>
            <thead>
              <tr>
                <th style={th}>Device</th><th style={th}>Station</th><th style={th}>Firmware</th>
                <th style={th}>Network</th><th style={th}>Health</th><th style={th}>Last reading</th><th style={th}></th>
              </tr>
            </thead>
            <tbody>
              {devices?.map(d => {
                const hb = d.heartbeat || {}
                const up = online(d)
                return (
                  <React.Fragment key={d.id}>
                    <tr style={{ borderTop: '1px solid var(--brand-border-soft, #1e2130)' }}>
                      <td style={td}>
                        <div style={{ fontWeight: 600 }}>{d.name || '(unnamed)'}</div>
                        <code style={mono}>{d.device_id}</code>
                        <div>{d.active ? (up ? <span style={{ color: '#86efac' }}>online</span> : <span style={{ color: '#fca5a5' }}>offline, seen {ago(d.last_seen_at)}</span>) : <span style={{ color: '#94a3b8' }}>disabled</span>}</div>
                      </td>
                      <td style={td}>
                        <select value={d.station_id || ''} style={{ ...inputStyle, padding: '4px 6px', fontSize: 12 }}
                          onChange={e => act(() => api.admin.updateDevice(d.id, e.target.value ? { station_id: Number(e.target.value) } : { clear_station: true }))}>
                          <option value="">(none, raw only)</option>
                          {stations.map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
                        </select>
                      </td>
                      <td style={td}>
                        <div><code style={mono}>{d.fw_version || '?'}</code></div>
                        <select value={d.channel} style={{ ...inputStyle, padding: '4px 6px', fontSize: 12, marginTop: 4 }}
                          onChange={e => act(() => api.admin.updateDevice(d.id, { channel: e.target.value }))}>
                          {CHANNELS.map(c => <option key={c} value={c}>{c}</option>)}
                        </select>
                        {d.last_ota_result && (
                          <div style={{ marginTop: 4, color: d.last_ota_result.result === 'updated' ? '#86efac' : '#fdba74' }} title={d.last_ota_result.error || ''}>
                            OTA: {d.last_ota_result.result}{d.last_ota_result.to ? ` ${d.last_ota_result.to}` : ''}
                          </div>
                        )}
                        {d.ota_check_pending && <div style={{ color: '#93c5fd' }}>check requested</div>}
                        {d.fast_until && <div style={{ color: '#93c5fd' }} title={`until ${new Date(d.fast_until).toLocaleTimeString()}`}>fast check-in on</div>}
                      </td>
                      <td style={td}>
                        <div>{hb.net || '?'}{hb.rssi ? ` (${hb.rssi} dBm)` : ''}</div>
                        {hb.eth && !/^up/.test(hb.eth.state) && <div style={{ color: '#fdba74', maxWidth: 220 }} title={hb.eth.state}>eth: {hb.eth.state.slice(0, 60)}</div>}
                        <div style={{ color: 'var(--brand-text-dim, #94a3b8)' }}>{hb.ip || d.last_ip || ''}</div>
                      </td>
                      <td style={td}>
                        <div>up {hb.uptime_ms ? `${Math.round(hb.uptime_ms / 3600000)}h` : '?'}, heap {hb.free_heap ? `${Math.round(hb.free_heap / 1024)}k` : '?'}</div>
                        <div>buffer {hb.buffer_depth ?? '?'}{hb.reset_reason ? `, reset: ${hb.reset_reason}` : ''}</div>
                        {hb.last_error_code && <div style={{ color: CODE_COLOR[hb.last_error_code] || '#fca5a5' }} title={ERROR_HINTS[hb.last_error_code] || ''}>serial: {hb.last_error_code}</div>}
                        {d.device_config_version != null && d.device_config_version < d.config_version && <div style={{ color: '#fde68a' }}>config pending</div>}
                      </td>
                      <td style={td}>
                        <div>{ago(d.last_reading_at)}</div>
                        {d.last_error && <div style={{ color: '#fca5a5', maxWidth: 220 }} title={d.last_error}>{d.last_error.slice(0, 80)}</div>}
                      </td>
                      <td style={{ ...td, whiteSpace: 'nowrap' }}>
                        <button style={btnGhost} onClick={() => setOpenId(openId === d.id ? null : d.id)}>{openId === d.id ? 'Close' : 'Details'}</button>
                      </td>
                    </tr>
                    {openId === d.id && (
                      <tr><td colSpan={7} style={{ padding: '0 10px 14px' }}>
                        <DeviceDetail device={d} onChanged={load} onSecret={setSecret} onError={setError} />
                      </td></tr>
                    )}
                  </React.Fragment>
                )
              })}
            </tbody>
          </table>
        </div>
        {devices?.length === 0 && <div style={{ color: 'var(--brand-text-faint, #475569)', padding: 12, fontSize: 12 }}>No devices provisioned yet.</div>}
      </div>

      <FirmwareCard releases={firmware} onChanged={load} onError={setError} />
    </div>
  )
}

function DeviceDetail({ device, onChanged, onSecret, onError }) {
  const c = device.config || {}
  const [cfg, setCfg] = useState({
    poll_interval_s: c.poll_interval_s, upload_interval_s: c.upload_interval_s,
    ota_check_interval_s: c.ota_check_interval_s, commands: (c.commands || []).join(', '),
    net_mode: c.net_mode || 'auto', wifi_ssid: c.wifi_ssid || '', wifi_pass: c.wifi_pass || '',
    serial_baud: c.serial_baud || 9600, serial_format: c.serial_format || '8N1',
  })
  const [msg, setMsg] = useState(null)

  const save = async () => {
    onError(null); setMsg(null)
    try {
      await api.admin.updateDevice(device.id, {
        config: {
          poll_interval_s: Number(cfg.poll_interval_s), upload_interval_s: Number(cfg.upload_interval_s),
          ota_check_interval_s: Number(cfg.ota_check_interval_s),
          commands: cfg.commands.split(/[\s,]+/).filter(Boolean),
          net_mode: cfg.net_mode, wifi_ssid: cfg.wifi_ssid, wifi_pass: cfg.wifi_pass,
          serial_baud: Number(cfg.serial_baud), serial_format: cfg.serial_format,
        },
      })
      setMsg('Saved. The device applies it on its next upload.')
      onChanged()
    } catch (e) { onError(e.message) }
  }
  const run = async (fn, ok) => {
    onError(null); setMsg(null)
    try { const r = await fn(); if (ok) setMsg(ok); onChanged(); return r } catch (e) { onError(e.message) }
  }
  const field = (key, label, props = {}) => (
    <label style={{ display: 'flex', flexDirection: 'column', fontSize: 11, color: 'var(--brand-text-dimmer, #64748b)', gap: 3 }}>
      {label}
      <input value={cfg[key]} onChange={e => setCfg({ ...cfg, [key]: e.target.value })} style={{ ...inputStyle, padding: '6px 8px' }} {...props} />
    </label>
  )

  return (
    <div style={{ background: 'var(--brand-bg, #0f1117)', borderRadius: 10, padding: 14 }}>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(170px, 1fr))', gap: 10, marginBottom: 10 }}>
        {field('poll_interval_s', 'Poll every (s)', { type: 'number', min: 30 })}
        {field('upload_interval_s', 'Upload every (s)', { type: 'number', min: 10 })}
        {field('ota_check_interval_s', 'Check firmware every (s)', { type: 'number', min: 300 })}
        {field('commands', 'Console commands (I-reports)')}
        <label style={{ display: 'flex', flexDirection: 'column', fontSize: 11, color: 'var(--brand-text-dimmer, #64748b)', gap: 3 }}>
          Network
          <select value={cfg.net_mode} onChange={e => setCfg({ ...cfg, net_mode: e.target.value })} style={{ ...inputStyle, padding: '6px 8px' }}>
            <option value="auto">Ethernet, WiFi backup</option>
            <option value="eth">Ethernet only</option>
            <option value="wifi">WiFi only</option>
          </select>
        </label>
        <label style={{ display: 'flex', flexDirection: 'column', fontSize: 11, color: 'var(--brand-text-dimmer, #64748b)', gap: 3 }}>
          Console serial
          <div style={{ display: 'flex', gap: 4 }}>
            <select value={cfg.serial_baud} onChange={e => setCfg({ ...cfg, serial_baud: e.target.value })} style={{ ...inputStyle, padding: '6px 8px', flex: 1 }}>
              {BAUDS.map(b => <option key={b} value={b}>{b}</option>)}
            </select>
            <select value={cfg.serial_format} onChange={e => setCfg({ ...cfg, serial_format: e.target.value })} style={{ ...inputStyle, padding: '6px 8px' }}>
              {FORMATS.map(f => <option key={f} value={f}>{f}</option>)}
            </select>
          </div>
        </label>
        {field('wifi_ssid', 'WiFi SSID')}
        {field('wifi_pass', 'WiFi password', { type: 'password' })}
      </div>
      <div style={{ fontSize: 11, color: 'var(--brand-text-dim, #94a3b8)', marginBottom: 10 }}>
        A new WiFi network pushed from here is tried once; if the board can't connect it falls back to the previous one.
        Only read-only inquiry commands (I.....) are accepted, never setup (S) commands.
      </div>
      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
        <button style={btn} onClick={save}>Save config</button>
        <button style={btnGhost} onClick={async () => {
          if (!window.confirm('Rotate the token? The board stops uploading until you enter the new one.')) return
          const r = await run(() => api.admin.rotateDeviceToken(device.id))
          if (r) onSecret({ device_id: r.device_id, token: r.token })
        }}>Rotate token</button>
        <button style={btnGhost} onClick={() => run(() => api.admin.updateDevice(device.id, { active: !device.active }))}>{device.active ? 'Disable' : 'Enable'}</button>
        {device.station_id && <button style={btnGhost} onClick={() => run(() => api.admin.redecodeDevice(device.id, 24), 'Re-decoded the last 24h.')}>Re-decode 24h</button>}
      </div>
      {msg && <div style={{ marginTop: 8, fontSize: 12, color: '#86efac' }}>{msg}</div>}
      <EthernetIpPanel device={device} onChanged={onChanged} onError={onError} />
      <DiagnosticsPanel device={device} onChanged={onChanged} onError={onError}
        onSerialApplied={(baud, format) => setCfg(x => ({ ...x, serial_baud: baud, serial_format: format }))} />
    </div>
  )
}

// ── Ethernet addressing (firmware 0.2.1+) ───────────────────────────────────
// Saved on its own (only these keys), so the main "Save config" never sends
// IP settings and can't overwrite a static IP entered on the board's setup
// hotspot. A pushed change is on trial on the device and reverts by itself
// if the board can't reach the cloud with it.

function EthernetIpPanel({ device, onChanged, onError }) {
  const c = device.config || {}
  const eth = device.heartbeat?.eth
  const cloudSet = c.eth_ip_mode != null
  const [f, setF] = useState({
    eth_ip_mode: c.eth_ip_mode || 'dhcp', static_ip: c.static_ip || '', static_mask: c.static_mask || '255.255.255.0',
    static_gw: c.static_gw || '', static_dns: c.static_dns || '',
  })
  const [msg, setMsg] = useState(null)
  const [maj, min, pat] = (device.fw_version || '0.0.0').split('.').map(Number)
  const supported = !device.fw_version || maj > 0 || min > 2 || (min === 2 && pat >= 1)

  const save = async () => {
    onError(null); setMsg(null)
    const body = f.eth_ip_mode === 'dhcp'
      ? { eth_ip_mode: 'dhcp' }
      : { ...f, static_dns: f.static_dns || null }
    if (f.eth_ip_mode !== 'dhcp' && !window.confirm(`Push ${f.eth_ip_mode} ${f.static_ip}/${f.static_mask} gw ${f.static_gw} to the board? If it can't reach the cloud with it, it reverts after about 3 minutes.`)) return
    try {
      await api.admin.updateDevice(device.id, { config: body })
      setMsg('Saved. The board applies it on its next upload and keeps it only if it can still reach the cloud.')
      onChanged()
    } catch (e) { onError(e.message) }
  }
  const clear = async () => {
    onError(null); setMsg(null)
    try {
      await api.admin.updateDevice(device.id, { config: { eth_ip_mode: null, static_ip: null, static_mask: null, static_gw: null, static_dns: null } })
      setMsg('Cloud IP override removed. The board keeps its current settings (change them on its setup hotspot or USB console).')
      onChanged()
    } catch (e) { onError(e.message) }
  }
  const inp = (key, label, ph) => (
    <label style={{ display: 'flex', flexDirection: 'column', fontSize: 11, color: 'var(--brand-text-dimmer, #64748b)', gap: 3 }}>
      {label}
      <input value={f[key]} placeholder={ph} onChange={e => setF({ ...f, [key]: e.target.value })} style={{ ...inputStyle, padding: '6px 8px' }} />
    </label>
  )

  return (
    <div style={{ marginTop: 16, borderTop: '1px solid var(--brand-border-soft, #1e2130)', paddingTop: 12 }}>
      <div style={{ fontWeight: 700, marginBottom: 4 }}>Ethernet IP</div>
      <div style={{ fontSize: 12, color: 'var(--brand-text-dim, #94a3b8)', marginBottom: 8 }}>
        {eth ? <>Board: <span style={{ color: /^up/.test(eth.state) ? '#86efac' : '#fdba74' }}>{eth.state}</span> · mode {eth.ip_mode}{eth.ip_source ? ` (address from ${eth.ip_source})` : ''}{eth.ip_trial ? ' · new settings on trial' : ''}</> : 'Board has not reported Ethernet state yet (needs firmware 0.2.1+).'}
        {eth?.ip_reverted && <div style={{ color: '#fca5a5' }}>Reverted pushed settings that couldn't reach the cloud: <code style={mono}>{eth.ip_reverted}</code></div>}
        {!cloudSet && <div>Not set from the cloud: the board uses whatever was set on its setup hotspot or USB console (default DHCP).</div>}
      </div>
      {!supported && <div style={{ fontSize: 12, color: '#fde68a', marginBottom: 8 }}>This board runs {device.fw_version}; Ethernet IP settings need firmware 0.2.1 or newer.</div>}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(150px, 1fr))', gap: 10, marginBottom: 10 }}>
        <label style={{ display: 'flex', flexDirection: 'column', fontSize: 11, color: 'var(--brand-text-dimmer, #64748b)', gap: 3 }}>
          Mode
          <select value={f.eth_ip_mode} onChange={e => setF({ ...f, eth_ip_mode: e.target.value })} style={{ ...inputStyle, padding: '6px 8px' }}>
            <option value="dhcp">DHCP</option>
            <option value="fallback">DHCP, static if no lease in 30 s</option>
            <option value="static">Static</option>
          </select>
        </label>
        {f.eth_ip_mode !== 'dhcp' && <>
          {inp('static_ip', 'IP address', '192.168.0.69')}
          {inp('static_mask', 'Netmask', '255.255.255.0')}
          {inp('static_gw', 'Gateway', '192.168.0.1')}
          {inp('static_dns', 'DNS (blank = gateway)', '')}
        </>}
      </div>
      <div style={{ display: 'flex', gap: 8 }}>
        <button style={btn} onClick={save}>Save Ethernet IP</button>
        {cloudSet && <button style={btnGhost} onClick={clear}>Remove cloud override</button>}
      </div>
      {msg && <div style={{ marginTop: 8, fontSize: 12, color: '#86efac' }}>{msg}</div>}
    </div>
  )
}

// ── Diagnostics (firmware 0.2.0+) ───────────────────────────────────────────

const WAIT_POLL_MS = 90_000
const WAIT_SCAN_MS = 270_000   // the scan itself takes 1-3 minutes on the device

function hexAscii(text, max = 4096) {
  const s = (text || '').slice(0, max)
  const lines = []
  for (let i = 0; i < s.length; i += 16) {
    const chunk = s.slice(i, i + 16)
    const hex = Array.from(chunk, ch => ch.charCodeAt(0).toString(16).padStart(2, '0').toUpperCase()).join(' ')
    const asc = Array.from(chunk, ch => { const c = ch.charCodeAt(0); return c >= 32 && c < 127 ? ch : '.' }).join('')
    lines.push(`${i.toString(16).padStart(4, '0')}  ${hex.padEnd(47)}  ${asc}`)
  }
  return lines.join('\n') || '(no bytes)'
}

function errs(d) {
  if (!d) return '-'
  const parts = [['frame', d.frame_err], ['parity', d.parity_err], ['break', d.break_cnt], ['ovf', d.fifo_ovf], ['full', d.buf_full]]
  const nz = parts.filter(([, v]) => v)
  return nz.length ? nz.map(([k, v]) => `${k} ${v}`).join(', ') : '0'
}

function CodeBadge({ code, ok }) {
  const c = code || (ok ? 'ok' : null)
  if (!c) return <span style={{ color: ok ? '#86efac' : '#fca5a5' }}>{ok ? 'ok' : 'failed'}</span>
  return <span style={{ color: CODE_COLOR[c] || '#fca5a5' }} title={ERROR_HINTS[c] || ''}>{c}</span>
}

function DiagnosticsPanel({ device, onChanged, onError, onSerialApplied }) {
  const [rows, setRows] = useState(null)
  const [scans, setScans] = useState([])
  const [openRow, setOpenRow] = useState(null)
  const [waiting, setWaiting] = useState(null)   // { kind, since, baseline, until }
  const [note, setNote] = useState(null)
  const hb = device.heartbeat || {}
  const timer = useRef(null)

  const load = async () => {
    const [r, sc] = await Promise.all([
      api.admin.deviceRaw(device.id, 20, { includeScans: false }),
      api.admin.deviceScans(device.id),
    ])
    setRows(r); setScans(sc)
    return { r, sc }
  }
  useEffect(() => { load().catch(e => onError(e.message)) }, [device.id])

  // While waiting for a result: refresh every 3 s until a newer reading of
  // the right kind arrives, or give up after the wait limit.
  useEffect(() => {
    if (!waiting) return undefined
    const tick = async () => {
      try {
        const { r, sc } = await load()
        const list = waiting.kind === 'scan' ? sc : r
        const fresh = list.find(x => x.id > waiting.baseline)
        if (fresh) {
          setWaiting(null)
          setNote(waiting.kind === 'scan' ? 'Scan result arrived.' : `Poll result arrived: ${fresh.error_code || (fresh.serial_ok ? 'ok' : 'failed')}.`)
          if (waiting.kind === 'poll') setOpenRow(fresh.id)
          onChanged()
          return
        }
      } catch (e) { /* keep waiting */ }
      if (Date.now() > waiting.until) {
        setWaiting(null)
        setNote('No result yet. The device may be offline, busy, or still on firmware 0.1.0 (which ignores these actions). The request stays queued until its next upload.')
        return
      }
      timer.current = setTimeout(tick, 3000)
    }
    timer.current = setTimeout(tick, 3000)
    return () => clearTimeout(timer.current)
  }, [waiting])

  const request = async (kind) => {
    onError(null); setNote(null)
    try {
      const list = kind === 'scan' ? scans : (rows || [])
      const baseline = list.reduce((m, x) => Math.max(m, x.id), 0)
      await (kind === 'scan' ? api.admin.serialScanDevice(device.id) : api.admin.pollDeviceNow(device.id))
      setWaiting({ kind, baseline, since: Date.now(), until: Date.now() + (kind === 'scan' ? WAIT_SCAN_MS : WAIT_POLL_MS) })
      onChanged()
    } catch (e) { onError(e.message) }
  }

  const simple = async (fn, ok) => {
    onError(null); setNote(null)
    try { await fn(); setNote(ok); onChanged(); return true } catch (e) { onError(e.message); return false }
  }

  const applyScan = async (best) => {
    if (!best) return
    if (!window.confirm(`Set the console serial to ${best.baud} ${best.format}? The device applies it on its next upload and uses it from the next poll.`)) return
    const ok = await simple(() => api.admin.updateDevice(device.id, { config: { serial_baud: best.baud, serial_format: best.format } }),
      `Applied ${best.baud} ${best.format}. Press Poll now to confirm.`)
    if (ok) onSerialApplied?.(best.baud, best.format)
  }

  const c = device.config || {}
  const tot = hb.uart_errs
  const [maj, min] = (device.fw_version || '0.0').split('.').map(Number)
  const oldFw = device.fw_version && (maj === 0 && min < 2)
  const latestScan = scans[0]
  const scanTable = latestScan?.diag?.scan || []
  const best = latestScan?.diag?.best ? scanTable.find(x => x.uart === latestScan.diag.best) : null

  return (
    <div style={{ marginTop: 16, borderTop: '1px solid var(--brand-border-soft, #1e2130)', paddingTop: 12 }}>
      <div style={{ fontWeight: 700, marginBottom: 4 }}>Diagnostics</div>
      <div style={{ fontSize: 12, color: 'var(--brand-text-dim, #94a3b8)', marginBottom: 10 }}>
        Console serial <code style={mono}>{hb.uart || `${c.serial_baud}-${(c.serial_format || '8N1').split('').join('-')}`}</code>
        {tot && <> · line errors since boot: {errs(tot)}</>}
        {hb.last_error_code && <> · last poll: <CodeBadge code={hb.last_error_code} /></>}
        {device.fast_until && <> · <span style={{ color: '#93c5fd' }}>fast check-in until {new Date(device.fast_until).toLocaleTimeString()}</span></>}
      </div>
      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
        <button style={btn} disabled={!!waiting} onClick={() => request('poll')}>Poll now</button>
        <button style={{ ...btn, background: '#475569' }} disabled={!!waiting} onClick={() => request('scan')}>Serial scan</button>
        <button style={btnGhost} onClick={() => simple(() => api.admin.rebootDevice(device.id), 'Reboot requested; happens after the next upload.')}>Reboot</button>
        <button style={btnGhost} onClick={() => simple(() => api.admin.requestDeviceOta(device.id), 'Firmware check requested; happens on the next upload.')}>Check firmware now</button>
        <label style={{ fontSize: 12, display: 'flex', gap: 6, alignItems: 'center', color: 'var(--brand-text-dim, #94a3b8)' }}
          title="Poll now / Serial scan buttons on the board's LAN status page. Default: on for dev and pilot, off for stable.">
          <input type="checkbox" checked={!!c.local_actions}
            onChange={e => simple(() => api.admin.updateDevice(device.id, { config: { local_actions: e.target.checked } }),
              `LAN page actions ${e.target.checked ? 'enabled' : 'disabled'}; applied on the next upload.`)} />
          LAN page actions
        </label>
      </div>
      {oldFw && (
        <div style={{ marginTop: 8, fontSize: 12, color: '#fde68a' }}>
          This board runs {device.fw_version}. Poll now, Serial scan and per-poll diagnostics need firmware 0.2.0 or newer
          (Reboot and Check firmware work on any version).
        </div>
      )}
      {waiting && (
        <div style={{ marginTop: 8, fontSize: 12, color: '#93c5fd' }}>
          Waiting for device (fast check-in on)... {Math.round((Date.now() - waiting.since) / 1000)}s
          {waiting.kind === 'scan' && ' · the scan itself takes 1-3 minutes'}
        </div>
      )}
      {note && <div style={{ marginTop: 8, fontSize: 12, color: '#86efac' }}>{note}</div>}

      <div style={{ fontWeight: 600, fontSize: 13, margin: '14px 0 6px' }}>Recent polls</div>
      {rows === null && <div style={{ fontSize: 12 }}>Loading...</div>}
      {rows?.length === 0 && <div style={{ fontSize: 12 }}>No raw readings yet.</div>}
      {rows?.length > 0 && (
        <div style={{ overflowX: 'auto' }}>
          <table style={{ width: '100%', borderCollapse: 'collapse', minWidth: 720 }}>
            <thead><tr>
              <th style={th}>Time</th><th style={th}>Command</th><th style={th}>Result</th><th style={th}>Bytes</th>
              <th style={th}>First byte</th><th style={th}>Duration</th><th style={th}>UART errors</th><th style={th}>Settings</th>
            </tr></thead>
            <tbody>
              {rows.map(r => {
                const d = r.diag || {}
                const open = openRow === r.id
                return (
                  <React.Fragment key={r.id}>
                    <tr onClick={() => setOpenRow(open ? null : r.id)} style={{ cursor: 'pointer', borderTop: '1px solid var(--brand-border-soft, #1e2130)', background: open ? '#111827' : 'transparent' }}>
                      <td style={td}>{new Date(r.captured_at).toLocaleString()}{r.time_estimated ? ' (est.)' : ''}</td>
                      <td style={td}><code style={mono}>{r.command}</code></td>
                      <td style={td}>
                        <CodeBadge code={r.error_code} ok={r.serial_ok} />
                        {r.decode_ok === false && <div style={{ color: '#fca5a5' }} title={r.decode_error}>decode failed</div>}
                      </td>
                      <td style={td}>{d.rx_len ?? (r.raw_text ? r.raw_text.length : 0)}{d.echo ? ' (echo)' : ''}</td>
                      <td style={td}>{d.first_byte_ms == null ? '-' : d.first_byte_ms < 0 ? 'never' : `${d.first_byte_ms} ms`}</td>
                      <td style={td}>{r.duration_ms ?? '?'} ms</td>
                      <td style={td}>{r.diag ? errs(d) : '-'}</td>
                      <td style={td}>{d.uart ? <code style={mono}>{d.uart}</code> : '-'}{d.attempt ? ` #${d.attempt}` : ''}</td>
                    </tr>
                    {open && (
                      <tr><td colSpan={8} style={{ padding: '4px 10px 12px' }}>
                        {(r.serial_error || ERROR_HINTS[r.error_code]) && r.error_code !== 'ok' && (
                          <div style={{ fontSize: 12, color: CODE_COLOR[r.error_code] || '#fca5a5', marginBottom: 6 }}>{r.serial_error || ERROR_HINTS[r.error_code]}</div>
                        )}
                        {r.decode_ok === false && <div style={{ fontSize: 12, color: '#fca5a5', marginBottom: 6 }}>Decode: {r.decode_error}</div>}
                        {d.tx_hex && <div style={{ fontSize: 12, marginBottom: 6 }}>Sent: <code style={mono}>{d.tx_hex}</code></div>}
                        <pre style={{ ...mono, fontSize: 11, background: '#0b0d12', padding: 8, borderRadius: 6, maxHeight: 300, overflow: 'auto', margin: 0 }}>{hexAscii(r.raw_text)}</pre>
                        <details style={{ marginTop: 6 }}>
                          <summary style={{ fontSize: 12, cursor: 'pointer' }}>Text</summary>
                          <pre style={{ ...mono, whiteSpace: 'pre-wrap', fontSize: 11, background: '#0b0d12', padding: 8, borderRadius: 6, maxHeight: 300, overflow: 'auto' }}>
                            {(r.raw_text || '').replace(/[\x01\x03]/g, '')}
                          </pre>
                        </details>
                        {r.diag && (
                          <details style={{ marginTop: 6 }}>
                            <summary style={{ fontSize: 12, cursor: 'pointer' }}>diag_json</summary>
                            <pre style={{ ...mono, fontSize: 11, background: '#0b0d12', padding: 8, borderRadius: 6, overflow: 'auto' }}>{JSON.stringify(r.diag, null, 2)}</pre>
                          </details>
                        )}
                      </td></tr>
                    )}
                  </React.Fragment>
                )
              })}
            </tbody>
          </table>
        </div>
      )}

      <div style={{ fontWeight: 600, fontSize: 13, margin: '14px 0 6px' }}>Serial scan</div>
      {!latestScan && <div style={{ fontSize: 12, color: 'var(--brand-text-dim, #94a3b8)' }}>No scan yet. A scan tries the first configured command at 1200-19200 baud in 8N1, 7E1 and 7O1 (1-3 minutes). It never changes settings by itself.</div>}
      {latestScan && (
        <div>
          <div style={{ fontSize: 12, marginBottom: 6 }}>
            {new Date(latestScan.captured_at).toLocaleString()} ·{' '}
            {best ? <span style={{ color: '#86efac' }}>best: <code style={mono}>{best.uart}</code></span> : <span style={{ color: '#fca5a5' }}>no baud/format got a clean reply</span>}
            {best && (best.baud !== c.serial_baud || best.format !== (c.serial_format || '8N1')) && (
              <button style={{ ...btn, padding: '4px 10px', marginLeft: 10 }} onClick={() => applyScan(best)}>Apply {best.baud} {best.format}</button>
            )}
            {best && best.baud === c.serial_baud && best.format === (c.serial_format || '8N1') && <span style={{ marginLeft: 8, color: 'var(--brand-text-dim, #94a3b8)' }}>(matches current settings)</span>}
          </div>
          <table style={{ borderCollapse: 'collapse', minWidth: 420 }}>
            <thead><tr><th style={th}>Settings</th><th style={th}>Result</th><th style={th}>Bytes</th><th style={th}>Framing errors</th></tr></thead>
            <tbody>
              {scanTable.map(x => (
                <tr key={x.uart} style={{ borderTop: '1px solid var(--brand-border-soft, #1e2130)', background: best && x.uart === best.uart ? '#14532d' : 'transparent' }}>
                  <td style={td}><code style={mono}>{x.uart}</code></td>
                  <td style={td}><CodeBadge code={x.error_code} /></td>
                  <td style={td}>{x.rx_len}</td>
                  <td style={td}>{x.frame_err}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {scans.length > 1 && <div style={{ fontSize: 11, color: 'var(--brand-text-dim, #94a3b8)', marginTop: 4 }}>{scans.length} scans kept; showing the newest.</div>}
        </div>
      )}
    </div>
  )
}

function FirmwareCard({ releases, onChanged, onError }) {
  const fileRef = useRef(null)
  const [channel, setChannel] = useState('dev')
  const [notes, setNotes] = useState('')
  const [busy, setBusy] = useState(false)

  const upload = async () => {
    const file = fileRef.current?.files?.[0]
    if (!file) { onError('Pick the firmware .bin first (firmware/esp32/build/tls_edge.bin).'); return }
    setBusy(true); onError(null)
    try {
      await api.admin.uploadFirmware({ file, channel, notes })
      fileRef.current.value = ''
      setNotes('')
      onChanged()
    } catch (e) { onError(e.message) } finally { setBusy(false) }
  }

  return (
    <div style={card}>
      <div style={{ fontWeight: 700, marginBottom: 4 }}>Firmware releases</div>
      <div style={{ fontSize: 12, color: 'var(--brand-text-dim, #94a3b8)', marginBottom: 12 }}>
        Upload <code>build/tls_edge.bin</code>; the version is read from the image. Devices on <b>dev</b> get dev, pilot and
        stable releases; <b>pilot</b> gets pilot and stable; <b>stable</b> gets stable only. Promote by changing a release's channel.
        Boards check hourly, or right away with "Check firmware now".
      </div>
      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginBottom: 14 }}>
        <input type="file" accept=".bin" ref={fileRef} style={{ fontSize: 12 }} />
        <select value={channel} onChange={e => setChannel(e.target.value)} style={inputStyle}>
          {CHANNELS.map(c => <option key={c} value={c}>{c}</option>)}
        </select>
        <input placeholder="Notes (optional)" value={notes} onChange={e => setNotes(e.target.value)} style={{ ...inputStyle, minWidth: 220 }} />
        <button style={btn} disabled={busy} onClick={upload}>{busy ? 'Uploading…' : 'Upload'}</button>
      </div>
      <table style={{ width: '100%', borderCollapse: 'collapse' }}>
        <thead><tr><th style={th}>Version</th><th style={th}>Channel</th><th style={th}>Size</th><th style={th}>SHA-256</th><th style={th}>Uploaded</th><th style={th}>Notes</th><th style={th}></th></tr></thead>
        <tbody>
          {releases.map(r => (
            <tr key={r.id} style={{ borderTop: '1px solid var(--brand-border-soft, #1e2130)', opacity: r.active ? 1 : 0.5 }}>
              <td style={td}><code style={mono}>{r.version}</code></td>
              <td style={td}>
                <select value={r.channel} style={{ ...inputStyle, padding: '4px 6px', fontSize: 12 }}
                  onChange={async e => { try { await api.admin.updateFirmware(r.id, { channel: e.target.value }); onChanged() } catch (err) { onError(err.message) } }}>
                  {CHANNELS.map(c => <option key={c} value={c}>{c}</option>)}
                </select>
              </td>
              <td style={td}>{Math.round(r.size / 1024)} KB</td>
              <td style={td}><code style={mono} title={r.sha256}>{r.sha256.slice(0, 12)}…</code></td>
              <td style={td}>{ago(r.created_at)}</td>
              <td style={td}>{r.notes}</td>
              <td style={td}>
                <button style={btnGhost} onClick={async () => { try { await api.admin.updateFirmware(r.id, { active: !r.active }); onChanged() } catch (err) { onError(err.message) } }}>
                  {r.active ? 'Withdraw' : 'Restore'}
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {releases.length === 0 && <div style={{ color: 'var(--brand-text-faint, #475569)', padding: 12, fontSize: 12 }}>No firmware uploaded yet.</div>}
    </div>
  )
}
