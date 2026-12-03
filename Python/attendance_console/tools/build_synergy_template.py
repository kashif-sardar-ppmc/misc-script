"""Build Synergy's Device Config template from ui/index.html (the single source of the page design).

  python tools/build_synergy_template.py <path to employ_assessment_system>

Writes attendance/templates/attendance/device_sync.html. Re-run after changing ui/index.html.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
src = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
target = Path(sys.argv[1]) / "attendance" / "templates" / "attendance" / "device_sync.html"


def rep(old, new):
    global src
    assert src.count(old) == 1, (old[:70], src.count(old))
    src = src.replace(old, new)


# --- Django values (outside {% verbatim %}) ------------------------------
rep('<meta name="sync-token" content="__SYNC_TOKEN__">\n<title>Device Sync</title>',
    '<meta name="csrf-token" content="{{ csrf_token }}">\n'
    '<meta name="api-base" content="{% url \'attendance:device_sync_page\' %}">\n'
    '<meta name="back-url" content="{% url \'attendance:attendance_home\' %}">\n'
    '<title>Device Config · Attendance</title>\n{% verbatim %}')
rep('</body>\n</html>', '</body>\n{% endverbatim %}\n</html>')
assert "{{" not in src.split("{% verbatim %}")[1] and "{%" not in src.split("{% verbatim %}")[1].replace("{% endverbatim %}", "")

# --- styles ---------------------------------------------------------------
rep('section[hidden]{display:none}', '''section[hidden]{display:none}
.agent{display:inline-flex;align-items:center;gap:6px;font-size:12px;font-weight:600;padding:4px 10px;border-radius:999px;white-space:nowrap;background:var(--surface-2);border:1px solid var(--border)}
.agent::before{content:"";width:8px;height:8px;border-radius:50%;background:var(--muted)}
.agent.on{color:var(--ok)} .agent.on::before{background:var(--ok)}
.agent.off{color:var(--bad)} .agent.off::before{background:var(--bad)}
.back{color:var(--muted);text-decoration:none;font-weight:600;white-space:nowrap}
.back:hover{color:var(--primary)}
@media (max-width:720px){.agent,.age{display:none}}''')

# --- header: back link + agent status -------------------------------------
rep('<header class="topbar">\n  <div class="wrap">\n',
    '<header class="topbar">\n  <div class="wrap">\n    <a class="back" id="backLink" href="#">&#8592; Attendance</a>\n')
rep('<h1>Attendance Device Sync</h1>', '<h1>Device Config</h1>')
rep('    <span class="age" id="dataAge"></span>\n',
    '    <span class="age" id="dataAge"></span>\n    <span class="agent" id="agentPill" title="">Office agent</span>\n')
rep('title="Read both devices now (about 12 requests)"',
    'title="The office agent reads both devices now (about 12 requests)"')

# --- offline banner ---------------------------------------------------------
rep('<main class="wrap">\n',
    '<main class="wrap">\n  <div class="note warn" id="agentBanner" hidden>&#9888;&#65039; <div><b>Office agent is offline.</b> '
    'The devices are on the office network, so Synergy reaches them through the agent. Start '
    '<b>Device Sync Agent</b> on the office PC. You can still view the last data below.</div></div>\n')
rep('<p class="sub">Click <b>Refresh from devices</b> to read both terminals. This only reads, it changes nothing.</p>',
    '<p class="sub">Click <b>Refresh from devices</b>. The office agent reads both terminals. This only reads, it changes nothing.</p>')

# --- report link ------------------------------------------------------------
rep('<a class="btn" id="reportBtn" href="/api/report" download>', '<a class="btn" id="reportBtn" href="#" download>')

# --- api(): Synergy URLs + CSRF ---------------------------------------------
rep('''const TOKEN = document.querySelector('meta[name="sync-token"]').content;''',
    '''const TOKEN = document.querySelector('meta[name="csrf-token"]').content;
const BASE = document.querySelector('meta[name="api-base"]').content;      // .../attendance/device-config/
document.getElementById("backLink").href = document.querySelector('meta[name="back-url"]').content;
document.getElementById("reportBtn").href = BASE + "api/report";''')
rep('''  const o = {...opts, headers:{"Content-Type":"application/json", "X-Sync-Token":TOKEN, ...(opts.headers||{})}};
  const r = await fetch(path, o);''',
    '''  const o = {...opts, credentials:"same-origin",
             headers:{"Content-Type":"application/json", "X-CSRFToken":TOKEN, ...(opts.headers||{})}};
  const r = await fetch(BASE + path.replace(/^\\//, ""), o);
  if(r.redirected && /login/i.test(r.url)){ location.reload(); throw new Error("Session expired"); }''')

# --- agent status -------------------------------------------------------------
rep('''  const has = S.state.has_data;
  $("welcome").hidden = has;''', '''  renderAgent(S.state.agent);
  const has = S.state.has_data;
  $("welcome").hidden = has;''')
rep('''// ---------- start ----------''', '''// ---------- office agent ----------
function renderAgent(a){
  if(!a) return;
  S.agent = a;
  const p = $("agentPill");
  p.className = "agent " + (a.online ? "on" : "off");
  p.textContent = a.online ? "Office agent online" : "Office agent offline";
  p.title = a.name ? `${a.name}${a.hostname && a.hostname !== a.name ? " (" + a.hostname + ")" : ""} - last seen ${ago(a.last_seen)}` : "The agent has never connected";
  $("agentBanner").hidden = !!a.online;
  if(!S.polling) $("refreshBtn").disabled = !a.online;
}
async function checkAgent(){            // Synergy only - never contacts the devices
  if(S.polling) return;
  let r; try{ r = await api("/api/job"); }catch(e){ return; }
  renderAgent(r.agent);
  if(r.job && r.job.state === "running"){ S.jobShown = null; startPolling(); }   // started by someone else
}

// ---------- start ----------''')
rep('''loadState(); loadStats();
setInterval(''', '''loadState(); loadStats();
setInterval(checkAgent, 20000);
setInterval(''')
rep('''  S.polling = setInterval(async () => {
    let job; try{ job = (await api("/api/job")).job; }catch(e){ return; }''', '''  S.polling = setInterval(async () => {
    let r; try{ r = await api("/api/job"); }catch(e){ return; }
    const job = r.job; renderAgent(r.agent);''')
rep('''      clearInterval(S.polling); S.polling = null; $("refreshBtn").disabled = false;''',
    '''      clearInterval(S.polling); S.polling = null; $("refreshBtn").disabled = !(S.agent && S.agent.online);''')

# --- job modal wording --------------------------------------------------------
rep('''${esc(new Date(s.at).toLocaleTimeString())} &middot; ${esc(s.text)}''',
    '''${s.at ? esc(new Date(s.at).toLocaleTimeString()) + " &middot; " : ""}${esc(s.text)}''')
rep('''<header><h3>${running ? "Reading devices..." : job.state === "done" ? "Updated" : "Refresh failed"}</h3>''',
    '''<header><h3>${job.status === "queued" ? "Waiting for the office agent..." : running ? "Reading devices..." : job.state === "done" ? "Updated" : job.status === "cancelled" ? "Not started" : "Refresh failed"}</h3>''')
rep('''<header><h3>${running ? "Syncing..." : "Sync finished"}</h3>''',
    '''<header><h3>${job.status === "queued" ? "Waiting for the office agent..." : running ? "Syncing..." : job.status === "cancelled" ? "Not started" : "Sync finished"}</h3>''')
rep('''<footer><span class="muted">Please keep this window open...</span><span></span></footer>''',
    '''<footer><span class="muted">The office agent is doing the work. You can close this page; it keeps going.</span><span></span></footer>''')
rep('''${job.report ? "Report saved: reports\\\\" + esc(job.report) : ""} &middot; ${job.api_requests} device requests''',
    '''${job.report ? "Report saved on the office PC: reports\\\\" + esc(job.report) + " &middot; " : ""}${job.api_requests} device requests${job.requested_by ? " &middot; by " + esc(job.requested_by) : ""}''')

target.parent.mkdir(parents=True, exist_ok=True)
target.write_text(src, encoding="utf-8")
print(f"wrote {target}")
