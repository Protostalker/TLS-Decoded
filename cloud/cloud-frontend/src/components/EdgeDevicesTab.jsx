import React, { useEffect, useRef, useState } from 'react'
import { api } from '../api/client.js'

// Admin -> Devices: ESP32 edge boards that read a station's TLS console over
// serial and phone home (cloud-api routers/devices.py, firmware/esp32/).
// Provision a board (token shown once), assign it to a station, push config
// (poll interval, WiFi, commands), request an OTA check / reboot, and
// publish firmware through the dev -> pilot -> stable channels.

const CHANNELS = ['dev', 'pilot', 'stable']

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
                      </td>
                      <td style={td}>
                        <div>{hb.net || '?'}{hb.rssi ? ` (${hb.rssi} dBm)` : ''}</div>
                        <div style={{ color: 'var(--brand-text-dim, #94a3b8)' }}>{hb.ip || d.last_ip || ''}</div>
                      </td>
                      <td style={td}>
                        <div>up {hb.uptime_ms ? `${Math.round(hb.uptime_ms / 3600000)}h` : '?'}, heap {hb.free_heap ? `${Math.round(hb.free_heap / 1024)}k` : '?'}</div>
                        <div>buffer {hb.buffer_depth ?? '?'}{hb.reset_reason ? `, reset: ${hb.reset_reason}` : ''}</div>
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
  })
  const [raw, setRaw] = useState(null)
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
        {field('wifi_ssid', 'WiFi SSID')}
        {field('wifi_pass', 'WiFi password', { type: 'password' })}
      </div>
      <div style={{ fontSize: 11, color: 'var(--brand-text-dim, #94a3b8)', marginBottom: 10 }}>
        A new WiFi network pushed from here is tried once; if the board can't connect it falls back to the previous one.
        Only read-only inquiry commands (I.....) are accepted, never setup (S) commands.
      </div>
      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
        <button style={btn} onClick={save}>Save config</button>
        <button style={btnGhost} onClick={() => run(() => api.admin.requestDeviceOta(device.id), 'Firmware check requested; happens on the next upload.')}>Check firmware now</button>
        <button style={btnGhost} onClick={() => run(() => api.admin.rebootDevice(device.id), 'Reboot requested; happens after the next upload.')}>Reboot</button>
        <button style={btnGhost} onClick={async () => {
          if (!window.confirm('Rotate the token? The board stops uploading until you enter the new one.')) return
          const r = await run(() => api.admin.rotateDeviceToken(device.id))
          if (r) onSecret({ device_id: r.device_id, token: r.token })
        }}>Rotate token</button>
        <button style={btnGhost} onClick={() => run(() => api.admin.updateDevice(device.id, { active: !device.active }))}>{device.active ? 'Disable' : 'Enable'}</button>
        <button style={btnGhost} onClick={() => api.admin.deviceRaw(device.id, 10).then(setRaw).catch(e => onError(e.message))}>Show raw readings</button>
        {device.station_id && <button style={btnGhost} onClick={() => run(() => api.admin.redecodeDevice(device.id, 24), 'Re-decoded the last 24h.')}>Re-decode 24h</button>}
      </div>
      {msg && <div style={{ marginTop: 8, fontSize: 12, color: '#86efac' }}>{msg}</div>}
      {raw && (
        <div style={{ marginTop: 12 }}>
          {raw.length === 0 && <div style={{ fontSize: 12 }}>No raw readings yet.</div>}
          {raw.map(r => (
            <details key={r.id} style={{ marginBottom: 6 }}>
              <summary style={{ fontSize: 12, cursor: 'pointer', color: r.serial_ok && r.decode_ok !== false ? 'inherit' : '#fca5a5' }}>
                {new Date(r.captured_at).toLocaleString()}{r.time_estimated ? ' (est.)' : ''} · {r.command} · {r.duration_ms ?? '?'} ms
                {!r.serial_ok && ` · serial: ${r.serial_error}`}{r.decode_ok === false && ` · decode: ${r.decode_error}`}
              </summary>
              <pre style={{ ...mono, whiteSpace: 'pre-wrap', fontSize: 11, background: '#0b0d12', padding: 8, borderRadius: 6, maxHeight: 300, overflow: 'auto' }}>
                {(r.raw_text || '').replace(/[\x01\x03]/g, '')}
              </pre>
            </details>
          ))}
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
