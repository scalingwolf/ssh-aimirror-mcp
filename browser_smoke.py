from playwright.sync_api import sync_playwright
import os, sys, socket, subprocess, tempfile, time
with tempfile.TemporaryDirectory() as d:
 p=subprocess.Popen([sys.executable,'mirror.py','dashboard'],env=dict(os.environ,MIRROR_HOME=d))
 try:
  # The dashboard needs a moment to start. Give up after 15 seconds, or when it has ended.
  deadline=time.monotonic()+15
  while True:
   try:
    socket.create_connection(('127.0.0.1',8787),1).close()
    break
   except OSError:
    if p.poll() is not None or time.monotonic()>deadline: raise
    time.sleep(.1)
  with sync_playwright() as w:
   b=w.chromium.launch()
   t=b.new_page()
   t.set_default_timeout(4000)
   t.on('pageerror',lambda e:print(e))
   t.add_init_script('''window.alertLog = []
   window.Notification = class {
     static async requestPermission() { return 'granted' }
     constructor(title) { window.alertLog.push(title) }
   }''')
   t.goto('http://127.0.0.1:8787')
   t.get_by_text('Scan fleet',exact=True).wait_for()
   t.locator('#alerts').click()
   t.locator('#layout').click()
   t.locator('#angle').press('ArrowRight')
   t.get_by_role('button',name='Inspect checkout').click()
   assert t.locator('#alias').inner_text() == 'checkout'
   t.get_by_text('Scan fleet',exact=True).click()
   t.get_by_text('Request checkout restart',exact=True).wait_for()
   t.locator('#graph [data-node=edge]').click()
   assert 'dependencies · checkout' in t.locator('#trace').inner_text(), t.locator('#trace').inner_text()
   t.locator('#graph [data-node=checkout]').click()
   assert 'fails · edge' in t.locator('#trace').inner_text()
   for label in ['Request checkout restart','Deny','Request checkout restart','Approve']:
    t.get_by_text(label,exact=True).click()
   t.get_by_text('verified',exact=True).first.wait_for()
   assert t.evaluate('window.alertLog') == ['Demo · Incident opened', 'Demo · Incident resolved']
   assert 'mismatch' in t.locator('#metrics').inner_text()
   t.locator('#layout').click()
   assert 'Resolved' in t.locator('#issues').inner_text()
   assert 'Docker image · mismatch' in t.locator('#fleet').inner_text()
   assert t.locator('article b').all_text_contents()==['active']*3
   t.locator('#replay').press('Home')
   assert t.locator('#incidentPanel').is_hidden()
   assert 'unobserved' in t.locator('#graph').inner_text()
   assert t.locator('li').count()==0
   t.locator('#replay').press('End')
   t.set_viewport_size({'width':360,'height':760})
   assert t.evaluate('document.body.scrollWidth<=innerWidth')
   t.route('**/state', lambda route: route.fulfill(status=403,body='Denied'))
   t.get_by_text('Session unavailable.',exact=False).wait_for(timeout=6500)
   assert t.locator('#fleet').count()==0
   print('UI passed')
 finally:
  p.terminate();p.wait()

from pathlib import Path
with sync_playwright() as w:
    browser = w.chromium.launch()
    page = browser.new_page(offline=True, viewport={"width": 360, "height": 760})
    page.set_default_timeout(4000)
    requests = []
    page.on("request", lambda request: requests.append(request.url))
    page.goto(Path("docs/index.html").resolve().as_uri())
    for action in ["Scan fleet", "Request checkout restart", "Deny",
                   "Request checkout restart", "Approve"]:
        page.get_by_text(action, exact=True).click()
    assert "Resolved" in page.locator("#issues").inner_text()
    assert page.locator("article b").all_text_contents() == ["active"] * 3
    assert all(url.startswith("file:") for url in requests)
    browser.close()

# Exercise large fleets in both the HTTP dashboard and the standalone demo.
# The snapshots contain only invented hosts; no SSH or real network is needed.
def fleet_snapshot(count):
    names = ['edge', 'checkout', 'ledger', 'worker-a', 'worker-b', 'cache', 'queue'][:count]
    return dict(hosts={name: {'service': name+'.service'} for name in names},
                latest={name: {} for name in names}, demo=False, events=[], incidents=[])


def check_host_search(page):
    search = page.locator('#hostSearch')
    assert search.is_visible()
    search.fill('WORKER')
    assert page.locator('#fleet article:visible strong').all_text_contents() == ['worker-a', 'worker-b']
    page.evaluate('draw()')  # The same redraw used for periodic updates.
    assert search.input_value() == 'WORKER'
    assert search.evaluate('(input) => input === document.activeElement')
    assert page.locator('#fleet article:visible strong').all_text_contents() == ['worker-a', 'worker-b']
    search.fill('missing')
    assert page.locator('#fleet article:visible').count() == 0
    assert page.locator('#hostSearchStatus').inner_text() == 'No hosts match your search.'
    search.fill('')
    assert page.locator('#fleet article:visible').count() == 7
    assert page.locator('#hostSearchStatus').is_hidden()


with sync_playwright() as w:
    browser = w.chromium.launch()
    page = browser.new_page()
    page.set_default_timeout(4000)
    page.route('http://mirror.test/', lambda route: route.fulfill(path='index.html', content_type='text/html'))
    page.route('http://mirror.test/app.js', lambda route: route.fulfill(path='app.js', content_type='application/javascript'))
    snapshot = fleet_snapshot(6)
    page.route('http://mirror.test/state', lambda route: route.fulfill(json=snapshot))
    page.goto('http://mirror.test/')
    page.locator('#fleet article').first.wait_for()
    assert page.locator('#hostSearch').is_hidden()
    snapshot = fleet_snapshot(7)
    page.reload()
    page.locator('#hostSearch').wait_for()
    check_host_search(page)

    # Use the very same rendered script embedded by build_demo.py.
    page = browser.new_page(offline=True)
    page.goto(Path('docs/index.html').resolve().as_uri())
    assert page.locator('#hostSearch').is_hidden()
    page.evaluate('(snapshot) => { offline.read = () => snapshot; data = offline.read(); draw() }',
                  fleet_snapshot(7))
    check_host_search(page)
    browser.close()
    print('Host search passed in live and offline dashboards')

    # Verify auto-reconnect clears stale readings, backs off, recovers, and stops on 401/redirect.
    browser = w.chromium.launch()
    reconnect_snapshot = {
        'demo': True,
        'hosts': {
            'edge': {'service': 'edge.service', 'depends_on': ['checkout']},
            'checkout': {'service': 'shop.service'},
            'ledger': {'service': 'ledger.service'},
        },
        'latest': {
            'edge': {'service': {'id': 1, 'at': int(time.time()), 'host': 'edge', 'task': 'service', 'result': 'active'}},
            'checkout': {'service': {'id': 1, 'at': int(time.time()), 'host': 'checkout', 'task': 'service', 'result': 'active'}},
            'ledger': {'service': {'id': 1, 'at': int(time.time()), 'host': 'ledger', 'task': 'service', 'result': 'active'}},
        },
        'events': [{'id': 1, 'at': int(time.time()), 'host': 'checkout', 'task': 'service', 'result': 'active', 'ticket': None}],
        'incidents': [{'id': 1, 'host': 'checkout', 'metric': 'service', 'initial': 'failed',
                       'latest': 'active', 'opened': int(time.time()), 'updated': int(time.time()), 'closed': None, 'samples': 1}],
    }
    mode = {'value': 'ok'}

    def handle_state(route):
        if mode['value'] == 'ok':
            route.fulfill(json=reconnect_snapshot)
        elif mode['value'] == 'down':
            route.abort('connectionfailed')
        elif mode['value'] == '401':
            route.fulfill(status=401, body='Unauthorized')
        elif mode['value'] == 'redirect':
            route.fulfill(status=302, headers={'Location': 'http://mirror.test/login'})

    page = browser.new_page()
    page.set_default_timeout(4000)
    page.route('http://mirror.test/', lambda route: route.fulfill(path='index.html', content_type='text/html'))
    page.route('http://mirror.test/app.js', lambda route: route.fulfill(path='app.js', content_type='application/javascript'))
    page.route('http://mirror.test/state', handle_state)
    page.goto('http://mirror.test/')
    page.locator('#fleet article').first.wait_for()
    assert page.locator('#events li').count() == 1
    assert page.locator('#issues .issue').count() == 1
    assert page.locator('#topology').is_visible()

    mode['value'] = 'down'
    page.locator('#message').filter(has_text='Retrying in 3s').wait_for(timeout=5000)
    assert 'Disconnected' in page.locator('#mode').inner_text()
    assert page.locator('#status').inner_text() == 'Disconnected'
    assert page.locator('#fleet article').count() == 0
    assert page.locator('#events li').count() == 0
    assert page.locator('#issues .issue').count() == 0
    assert page.locator('#topology').is_hidden()
    assert page.locator('#detail').is_hidden()
    assert page.locator('#incidentPanel').is_hidden()
    assert page.locator('#actions button').count() == 0

    page.locator('#message').filter(has_text='Retrying in 6s').wait_for(timeout=6000)
    mode['value'] = 'ok'
    page.locator('#fleet article').first.wait_for(timeout=9000)
    assert page.locator('#fleet article').count() == 3
    assert page.locator('#status').inner_text() == 'Live'

    mode['value'] = '401'
    page.get_by_text('Session unavailable.', exact=False).wait_for(timeout=5000)
    assert page.locator('#fleet').count() == 0

    mode['value'] = 'ok'
    page.goto('http://mirror.test/')
    page.locator('#fleet article').first.wait_for()
    mode['value'] = 'redirect'
    page.get_by_text('Session unavailable.', exact=False).wait_for(timeout=5000)
    assert page.locator('#fleet').count() == 0
    browser.close()
    print('Auto-reconnect and session-end checks passed')
