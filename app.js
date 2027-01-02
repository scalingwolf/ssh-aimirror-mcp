const el = id => document.getElementById(id)
let data, frozen, last, selected, previous
let alertsOn = false
el('layout').onclick = () => {
  const on = el('fleet').classList.toggle('spatial')
  el('layout').setAttribute('aria-pressed', String(on))
  el('rotate').hidden = !on
}
el('angle').oninput = e => el('fleet').style.setProperty('--angle', e.target.value+'deg')
el('alerts').onclick = async () => {
  if (!alertsOn && (!('Notification' in window) || await Notification.requestPermission() !== 'granted')) {
    el('message').textContent = 'Notifications unavailable. Check browser permissions.'
    return
  }
  alertsOn = !alertsOn
  previous = null
  el('alerts').textContent = alertsOn ? 'Disable alerts' : 'Enable alerts'
  el('alerts').setAttribute('aria-pressed', String(alertsOn))
  el('message').textContent = alertsOn ? 'New incident changes only · keep this tab open' : 'Alerts off'
  if (alertsOn && data) notifyChanges(data)
}
function notifyChanges(snapshot) {
  if (!alertsOn) return
  const next = new Map(snapshot.incidents.map(item=>[item.id, Boolean(item.closed)]))
  if (previous) {
    for (const item of snapshot.incidents) {
      if (previous.get(item.id) === Boolean(item.closed)) continue
      if (item.closed && !previous.has(item.id)) continue
      try {
        new Notification((snapshot.demo ? 'Demo · ' : '') + (item.closed ? 'Incident resolved' : 'Incident opened'),
          {body: item.host+' · '+item.metric+' · '+item.latest, tag:'mirror-'+item.id})
      } catch {
        el('message').textContent = 'This browser cannot display notifications'
      }
    }
  }
  previous = next
}
el('close').onclick = () => { selected = null; draw() }
document.addEventListener('keydown', e => {
  if (e.key !== 'Escape' || !selected) return
  const host = selected
  selected = null
  draw()
  ;[...el('fleet').querySelectorAll('article')].find(card => card.dataset.host === host)?.focus({preventScroll:true})
})
function details(host, spec, observation) {
  el('alias').textContent = host
  el('unit').textContent = spec.service + (spec.container ? ' · Docker / '+spec.container : '') +
    (spec.kubernetes ? ' · '+Object.values(spec.kubernetes).join(' / ') : '')
  el('metrics').replaceChildren()
  for (const key of ['service','disk','load','containers','deployment','rollout','cloud']) {
    const row = observation(key)
    if (!row) continue
    const tile = document.createElement('div')
    const title = document.createElement('small')
    title.textContent = key
    const stamp = document.createElement('small')
    stamp.textContent = new Date(row.at*1000).toLocaleString()
    tile.append(title,row.result,stamp)
    el('metrics').append(tile)
  }
  el('note').textContent = frozen ? 'Replay · recent events only' : 'Latest observations · check each timestamp before acting'
}
function button(title, path) {
  const b = document.createElement('button')
  b.textContent = title
  b.onclick = async () => {
    b.disabled = true
    try {
      const r = typeof offline !== 'undefined' ? offline.act(path) : await fetch('/' + path, {method:'POST',headers:{'X-Demo':'1'}})
      if (!r.ok) alert('Action unavailable. Refresh the current state.')
      await refresh()
    } finally { b.disabled = false }
  }
  el('actions').append(b)
}
function topology(hosts, rows) {
  const names = Object.keys(hosts)
  const forward = new Map(names.map(h=>[h,hosts[h].depends_on || []]))
  const reverse = new Map(names.map(h=>[h,[]]))
  for (const [h,deps] of forward) for (const d of deps) reverse.get(d).push(h)
  const root = selected || names.find(h=>forward.get(h).length && reverse.get(h).length) ||
    names.find(h=>forward.get(h).length)
  el('topology').hidden = !names.some(h=>forward.get(h).length)
  if (el('topology').hidden) return
  const graph = el('graph')
  const focus = graph.contains(document.activeElement) ? document.activeElement.dataset.node : null
  graph.replaceChildren()
  const observation = h => frozen ? rows.find(e=>e.host===h && e.task==='service') : data.latest[h].service
  const now = frozen ? rows[0]?.at : Math.floor(Date.now()/1000)
  function status(h) {
    const row = observation(h)
    if (!row) return 'unobserved'
    const age = now - row.at
    return age>180 || age<0 ? 'stale · '+row.result : row.result
  }
  function group(title, nodes, center=false) {
    const box = document.createElement('div')
    const label = document.createElement('label')
    label.textContent = title
    box.append(label)
    if (!nodes.length) box.append(' · none')
    for (const h of nodes) {
      const b = document.createElement('button')
      b.textContent = h
      b.dataset.node = h
      b.setAttribute('aria-pressed', String(center))
      const state = status(h)
      b.className = state==='active' ? 'good' : ['failed','inactive'].includes(state) ? 'warn' : ''
      const sub = document.createElement('small')
      sub.textContent = state
      b.append(sub)
      b.onclick = () => {
        selected = h
        draw()
        graph.querySelector('[aria-pressed=true]').focus({preventScroll:true})
      }
      box.append(b)
    }
    graph.append(box)
  }
  function arrow(visible) {
    const span = document.createElement('span')
    span.textContent = visible ? '→' : ''
    graph.append(span)
  }
  group('Direct callers',reverse.get(root))
  arrow(reverse.get(root).length)
  group('Selected service',[root],true)
  arrow(forward.get(root).length)
  group('Direct dependencies',forward.get(root))
  if (focus) [...graph.querySelectorAll('button')].find(b=>b.dataset.node===focus)?.focus({preventScroll:true})
  function reach(edges) {
    const queue = [root], seen = new Set(queue)
    for (const h of queue) for (const next of edges.get(h)) {
      if (!seen.has(next)) { seen.add(next); queue.push(next) }
    }
    return queue.slice(1)
  }
  const failing = reach(forward).filter(h=>['failed','inactive'].includes(status(h)))
  const affected = reach(reverse)
  el('trace').textContent = 'Possible impact if '+root+' fails · '+(affected.join(', ') || 'no configured callers')+
    '   /   Recent failed or inactive dependencies · '+(failing.join(', ') || 'none observed')
}
function filterFleet() {
  const cards = [...el('fleet').querySelectorAll('article')]
  const enabled = cards.length > 6
  el('hostSearchRow').hidden = !enabled
  const query = enabled ? el('hostSearch').value.trim().toLowerCase() : ''
  let matches = 0
  for (const card of cards) {
    card.hidden = !card.dataset.host.toLowerCase().includes(query)
    if (!card.hidden) matches++
  }
  const status = el('hostSearchStatus')
  status.hidden = !enabled || matches !== 0
  const message = status.hidden ? '' : 'No hosts match your search.'
  if (status.textContent !== message) status.textContent = message
}
el('hostSearch').oninput = filterFleet
function draw() {
  const source = frozen || data
  if (!source) return
  const {hosts, demo, events} = source
  const scrub = el('replay')
  scrub.max = events.length
  if (!frozen) scrub.value = events.length
  const rows = events.slice(events.length - Number(scrub.value))
  el('status').textContent = frozen ? 'Replay · slide right for live' : 'Live'
  el('mode').textContent = demo ? '●  Simulation' : '●  SSH · observation only'
  el('intro').textContent = demo ? 'Scan three simulated hosts. Review the checkout failure, then approve or deny a recovery.' :
    'Latest observations from MCP calls. Run investigate to refresh a host.'
  const recent = rows.find(e=>['service','disk','load','containers','deployment'].includes(e.task))
  el('route').textContent = recent ? recent.host+' / '+recent.task+' · '+recent.result : 'Waiting for a scan'
  el('incidentPanel').hidden = !!frozen
  const issues = el('issues')
  issues.replaceChildren()
  if (!frozen) {
    if (!data.incidents.length) issues.textContent = 'No recorded incidents'
    for (const item of data.incidents) {
      const box = document.createElement('div')
      box.className = 'issue' + (item.closed ? ' resolved' : '')
      box.textContent = (item.closed ? 'Resolved' : 'Open')+' · '+item.host+' / '+item.metric+' · '+item.initial+' → '+item.latest
      const details = document.createElement('small')
      details.textContent = 'Opened '+new Date(item.opened*1000).toLocaleString()+' · '+item.samples+' observations · '+(item.closed ? 'Closed ' : 'Updated ')+new Date(item.updated*1000).toLocaleString()
      box.append(details)
      issues.append(box)
    }
  }
  topology(hosts, rows)
  const focusHost = document.activeElement?.dataset?.host
  el('detail').hidden = !selected
  el('fleet').replaceChildren()
  for (const host of Object.keys(hosts)) {
    const observation = key => frozen ? rows.find(e=>e.host===host && e.task===key) : data.latest[host][key]
    const value = key => observation(key)?.result || '—'
    const state = value('service')
    const card = document.createElement('article')
    card.style.setProperty('--tone', state === 'active' ? '#62e5cb' : state === '—' ? '#91adce' : '#ffac73')
    card.innerHTML = '<b></b><strong></strong><div class="rack"><div class="tower"><i></i><i></i><i></i></div></div><footer></footer>'
    card.querySelector('strong').textContent = host
    card.querySelector('b').textContent = state
    for (const [key,label] of [['disk','Root disk'],['load','1m load'],['containers','Containers']]) {
      const metric = document.createElement('div')
      metric.innerHTML = '<small>'+label+'</small>'
      metric.append(value(key))
      card.querySelector('footer').append(metric)
    }
    if (recent?.host===host) card.className = 'focus'
    const stamp = document.createElement('time')
    const at = observation('service')?.at
    stamp.textContent = at ? 'Service · '+new Date(at*1000).toLocaleString() : 'Service not checked'
    card.append(stamp)
    if (observation('deployment')) {
      const badge = document.createElement('time')
      badge.textContent = 'Docker image · '+value('deployment')
      badge.style.color = value('deployment')==='match' ? '#62e5cb' : '#ffac73'
      card.append(badge)
    }
    card.tabIndex = 0
    card.dataset.host = host
    card.setAttribute('role','button')
    card.setAttribute('aria-label','Inspect '+host)
    card.setAttribute('aria-pressed',String(selected===host))
    if (selected===host) {
      card.classList.add('selected')
      details(host, hosts[host], observation)
    }
    card.onclick = () => { selected = host; draw() }
    card.onkeydown = e => {
      if (e.key==='Enter' || e.key===' ') { e.preventDefault(); card.click() }
    }
    el('fleet').append(card)
    if (focusHost === host) card.focus({preventScroll:true})
  }
  filterFleet()
  el('actions').replaceChildren()
  if (demo && !frozen) {
    button('Scan fleet','scan')
    const pending = rows.find(e => e.task==='requested' && e.host==='checkout' &&
      Date.now()/1000-e.at<300 && !rows.some(r=>r.ticket===e.ticket && ['approved','denied'].includes(r.task)))
    if (pending) {
      el('actions').append('Restart checkout · shop.service?')
      button('Approve','approve/'+pending.ticket)
      button('Deny','deny/'+pending.ticket)
    } else if (data.latest.checkout.service?.result==='failed') {
      button('Request checkout restart','request')
    }
  }
  el('events').replaceChildren()
  for (const e of rows) {
    const li = document.createElement('li')
    for (const v of [new Date(e.at*1000).toLocaleTimeString(),e.host,e.task,e.result+(e.ticket?' · '+e.ticket:'')]) {
      const cell = document.createElement('span')
      cell.textContent = v
      li.append(cell)
    }
    el('events').append(li)
  }
}
el('replay').oninput = e => {
  if (!frozen && !data) return
  frozen = e.target.value===e.target.max ? null : frozen || data
  draw()
}
const POLL_MS = 1500
const MAX_BACKOFF_MS = 30000
const REQUEST_TIMEOUT_MS = 8000
let refreshTimer = null
let refreshing = false
let stopped = false
let sessionEnded = false
let disconnected = false
let failureCount = 0
let activeController = null

function isSessionEnded(response) {
  return response.type === 'opaqueredirect' ||
    response.redirected ||
    (response.status >= 300 && response.status < 400) ||
    response.status === 401 ||
    response.status === 403
}

function stopPolling() {
  stopped = true
  if (refreshTimer !== null) {
    clearTimeout(refreshTimer)
    refreshTimer = null
  }
  if (activeController) {
    activeController.abort()
    activeController = null
  }
}

function handlePageShow(event) {
  if (!event.persisted || sessionEnded || !stopped) return
  stopped = false
  refresh()
}

function scheduleRefresh(delay) {
  if (stopped) return
  if (refreshTimer !== null) clearTimeout(refreshTimer)
  refreshTimer = setTimeout(refresh, delay)
}

function endSession() {
  sessionEnded = true
  stopPolling()
  document.body.textContent = 'Session unavailable. Sign in again or check the connection, then reload.'
  data = frozen = last = selected = previous = null
}

function showDisconnected(delay) {
  disconnected = true
  data = frozen = last = selected = previous = null
  const notice = 'Connection lost. Retrying in ' + Math.round(delay / 1000) + 's…'
  el('mode').textContent = '●  Disconnected'
  el('intro').textContent = notice
  el('status').textContent = 'Disconnected'
  el('route').textContent = 'Waiting for the dashboard to come back'
  el('message').textContent = notice
  el('topology').hidden = true
  el('graph').replaceChildren()
  el('trace').textContent = ''
  el('hostSearchRow').hidden = true
  el('hostSearchStatus').hidden = true
  el('hostSearchStatus').textContent = ''
  el('fleet').replaceChildren()
  el('actions').replaceChildren()
  el('detail').hidden = true
  el('metrics').replaceChildren()
  el('incidentPanel').hidden = true
  el('issues').replaceChildren()
  el('events').replaceChildren()
  const scrub = el('replay')
  scrub.max = 0
  scrub.value = 0
}

async function refresh() {
  if (stopped || refreshing) return
  if (refreshTimer !== null) {
    clearTimeout(refreshTimer)
    refreshTimer = null
  }
  refreshing = true
  let nextDelay = POLL_MS
  let timeoutId = null
  try {
    if (typeof offline !== 'undefined') data = offline.read()
    else {
      const controller = new AbortController()
      activeController = controller
      timeoutId = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS)
      const response = await fetch('/state', {
        redirect: 'manual',
        cache: 'no-store',
        signal: controller.signal,
      })
      if (stopped) return
      if (isSessionEnded(response)) {
        endSession()
        return
      }
      if (!response.ok) throw new Error('Dashboard unavailable')
      data = await response.json()
      if (stopped) return
    }
    if (disconnected) {
      disconnected = false
      el('message').textContent = alertsOn ? 'New incident changes only · keep this tab open' : 'Select a rack for details'
    }
    failureCount = 0
    notifyChanges(data)
    const key = data.events[0]?.id + ':' + Math.floor(Date.now()/5000)
    if (!frozen && key!==last) { draw(); last=key }
  } catch {
    if (stopped) return
    if (typeof offline === 'undefined') {
      failureCount++
      nextDelay = Math.min(POLL_MS * 2 ** failureCount, MAX_BACKOFF_MS)
      showDisconnected(nextDelay)
    }
  } finally {
    if (timeoutId !== null) clearTimeout(timeoutId)
    activeController = null
    refreshing = false
    scheduleRefresh(nextDelay)
  }
}
function poll() { return refresh() }
if (typeof window !== 'undefined' && window.addEventListener) {
  window.addEventListener('pagehide', stopPolling)
  window.addEventListener('pageshow', handlePageShow)
}
refresh()
