import { icon, artwork } from './icons.js';

const $ = selector => document.querySelector(selector);
const esc = text => String(text ?? '').replace(/[&<>"']/g, ch =>
  ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'})[ch]);
const spinning = '<span class="spinner"></span>';
const modal = $('#modal');
const storage = {
  read: key => localStorage.getItem('switch.' + key),
  save: (key, value) => localStorage.setItem('switch.' + key, value)
};
const small = matchMedia('(max-width: 700px)');
const isServing = m => m.status === 'serving';
const canSaveAdapter = m => state?.login && m.compose_service && !m.ephemeral &&
  (m.status === 'stopped' || isServing(m));
const canStart = m => ['stopped', 'failed', 'sleeping'].includes(m.status);
const canStop = m => !['stopped', 'failed', 'dead', 'paused'].includes(m.status) && !m.ephemeral;
const modelById = id => state?.models.find(m => m.id === id);
const activePeers = m => state.models.filter(peer => peer.id !== m.id && isServing(peer) && canStop(peer));
const webui = () => storage.read('webui') || state?.webui || '';
const weight = m => m.weights.find(w => w === storage.read('weight.' + m.name)) || m.weights[0];
const weightLabel = (m, id) => id === m.weights[0] ? 'Base model' : id;
const size = n => n == null ? '—' : n.toFixed(1) + ' GiB';
const percent = n => Math.round(n * 100) + '%';
const budget = m => m.budget && state.gpu.total && state.gpu.kind !== 'System memory'
  ? m.budget * state.gpu.total : null;
const date = seconds => new Date(seconds * 1000).toLocaleString(undefined,
  {month:'short', day:'numeric', hour:'numeric', minute:'2-digit', second:'2-digit'});
const statusLabel = {serving:'Serving', running:'Running', loading:'Loading', stopped:'Stopped',
  sleeping:'Sleeping', failed:'Failed', restarting:'Restarting', dead:'Unavailable', paused:'Paused'};
let state, poll, watching, messageTimer, pending = false, polling = false, offline = false;

document.querySelectorAll('[data-icon]').forEach(node => {
  node.innerHTML = icon(node.dataset.icon, node.closest('.link') ? 16 : 19);
});

async function request(path, data) {
  const options = {headers: {'X-Model-UI':'1'}, signal:AbortSignal.timeout(20000)};
  if (data) {
    options.method = 'POST';
    options.body = JSON.stringify(data);
    options.headers['Content-Type'] = 'application/json';
  }
  const response = await fetch('/api/' + path, options);
  if (response.status === 401) {
    location.replace('/');
    throw new Error('Please sign in again.');
  }
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || 'Request failed.');
  return payload;
}

function toast(text, error = false) {
  const node = $('#toast');
  node.classList.toggle('error', error);
  node.innerHTML = `${icon(error ? 'info' : 'check')}<span>${esc(text)}</span>
    <button class="icon" data-click="dismiss" aria-label="Dismiss">${icon('close',16)}</button>`;
  node.hidden = false;
  clearTimeout(messageTimer);
  messageTimer = setTimeout(() => node.hidden = true, error ? 13000 : 4500);
}

function showHardware(gpu) {
  const {name, util, temp, power, total, available, kind} = gpu;
  const count = small.matches ? 50 : 108;
  const amount = total - available;
  const sensor = (key, label, cls='') =>
    `<span class="sensor ${cls}">${icon(key,16)}${label}</span>`;
  const node = $('#hardware');
  node.hidden = !name && !total;
  node.innerHTML = `<div class="hardware-head">
    <h2>${icon('chip',21)}${esc(name || state.host)}<span class="memory-kind">${kind}</span></h2>
    <div class="sensors">
      ${util == null ? '' : sensor('pulse', util+'% GPU')}
      ${temp == null ? '' : sensor('temp', temp+'°C')}
      ${power == null ? '' : sensor('bolt', Math.round(power)+' W', 'power')}
    </div>
    </div>
    ${total ? `<div class="meter" role="meter" aria-label="${kind} used" aria-valuenow="${Math.round(amount/total*100)}"
          aria-valuetext="${size(amount)} of ${size(total)}">
        ${Array.from({length:count}, (_,i) => i < Math.round(count*amount/total) ? '<i class="lit"></i>' : '<i></i>').join('')}
      </div>
      <div class="bar-labels"><span><b>${size(amount)}</b> <span class="slash">/</span> ${size(total)}</span>
      <span class="free">${size(available)} available</span></div>` : ''}`;
}

function card(m, hue) {
  const title = esc(m.title);
  const serving = isServing(m);
  const peers = activePeers(m);
  const disabled = state.job || pending || offline ? 'disabled' : '';
  const context = m.context && m.context % 1024 === 0 ? (m.context / 1024) + 'K' : m.context?.toLocaleString();
  const buttons = [];
  if (serving && peers.length) {
    buttons.push(`<button data-click="switch" class="secondary" ${disabled}>${icon('swap',17)}Serve only</button>`);
  } else if (serving && webui()) {
    buttons.push(`<a class="secondary" href="${esc(chatURL(weight(m)))}" target="_blank" rel="noopener noreferrer">${icon('chat',16)}Open chat</a>`);
  } else if (canStart(m)) {
    const verb = m.status === 'sleeping' ? 'Wake' : 'Start';
    buttons.push(`<button data-click="start" class="primary" title="${verb} without stopping other models" ${disabled}>${icon('play',17)}${verb}</button>`);
    if (peers.length) {
      buttons.push(`<button data-click="switch" class="secondary" title="Choose which models to stop first" ${disabled}>${icon('swap',17)}Switch</button>`);
    }
  }
  if (canStop(m)) {
    buttons.push(`<button data-click="stop" class="subtle stop" ${disabled}>${icon('stop',17)}Stop</button>`);
  } else if (!buttons.length || canStart(m)) {
    buttons.push('<button data-click="details" class="subtle">Details</button>');
  }
  const weightText = serving ? weightLabel(m, weight(m)) : 'Base model';
  return `<div class="card-head">
      ${artwork(hue)}
      <div class="card-top">
        <span class="status ${esc(m.status)}"><i class="dot"></i>${esc(statusLabel[m.status] || m.status)}
        ${m.requests > 0 ? `<span class="requests">· ${m.requests} active</span>` : ''}</span>
        <button class="icon more" aria-label="${title} options" aria-expanded="false" data-click="more">${icon('dots',21)}</button>
      </div>
      <h2 title="${title}">${title}</h2>
      <div class="container">${icon('cube',15)}<span>${esc(m.name)}</span>${m.endpoint ? `<span>·</span><span>:${m.endpoint[1]}</span>` : ''}</div>
    </div>
    <div class="card-body">
      <dl>
        <div><dt>${icon('memory')}Memory budget</dt>
          <dd>${m.budget ? (budget(m) ? `${size(budget(m))} <small>(${percent(m.budget)})</small>` : percent(m.budget)) : 'Default'}</dd></div>
        <div><dt>${icon('context')}Context window</dt><dd>${esc(context || 'Auto')}${context ? ' tokens' : ''}</dd></div>
        <div><dt>${icon('layers')}Weights</dt><dd>${serving
          ? `<button class="weight" data-click="weights" aria-label="Choose weights for ${title}"><span>${esc(weightText)}</span>${icon('down',15)}</button>` : esc(weightText)}
          ${canSaveAdapter(m) ? `<button class="add-lora subtle" data-click="add-lora" aria-label="Add LoRA adapter to ${title}" title="Add LoRA adapter" ${disabled}>${icon('plus',14)}LoRA</button>` : ''}
        </dd></div>
      </dl>
      <div class="card-bottom">${buttons.join('')}</div>
    </div>`;
}

function render() {
  const {gpu, models, host, job} = state;
  showHardware(gpu);
  const link = $('#open-webui');
  link.hidden = !webui();
  link.href = webui();
  $('#add').disabled = !!job || pending || offline;
  $('#add').hidden = state.restricted;
  $('#host').textContent = 'Connected to ' + host;
  const n = models.filter(isServing).length;
  $('#running').textContent = n + ' of ' + models.length + ' serving';
  $('footer').hidden = offline;
  const progress = $('#progress');
  progress.hidden = !job;
  if (job) {
    watching = job.id;
    progress.innerHTML = `${spinning}<span>${esc(job.message)}</span>${job.cancelable
      ? '<button data-click="abort" class="subtle">Cancel</button>' : ''}`;
  }
  const cards = $('#cards');
  if (!models.length) {
    cards.innerHTML = `<div class="empty">${icon('cube',28)}<h2>No model containers</h2>
      <span>${state.restricted ? 'Check the configured container names.' : 'Add a model or start a vLLM container in Docker.'}</span></div>`;
    return;
  }
  cards.querySelector('.empty')?.remove();
  for (const child of [...cards.children]) {
    if (!modelById(child.dataset.id)) child.remove();
  }
  models.forEach((m, i) => {
    let node = document.getElementById('card-' + m.id);
    if (!node) {
      node = document.createElement('article');
      node.dataset.id = m.id;
      node.id = 'card-' + m.id;
      cards.insertBefore(node, cards.children[i] || null);
    }
    const hue = i % 6;
    const key = JSON.stringify([m, hue, activePeers(m).length, gpu.total, !!job, pending, offline, storage.read('weight.'+m.name), webui(), state.registration]);
    if (node.renderKey === key || node.querySelector('.menu')) return;
    const focus = node.contains(document.activeElement) && document.activeElement.dataset.click;
    node.className = 'card' + (isServing(m) ? '' : ' off');
    node.dataset.hue = hue;
    node.innerHTML = card(m, hue);
    node.renderKey = key;
    if (focus) node.querySelector(`[data-click="${focus}"]`)?.focus({preventScroll:true});
  });
}

function schedule() {
  clearTimeout(poll);
  const seconds = Number(storage.read('interval') ?? 5);
  if (!document.hidden && (seconds || watching || state?.job)) {
    poll = setTimeout(refresh, watching || state?.job ? 1200 : seconds * 1000);
  }
}
async function refresh(manual = false) {
  if (polling) return;
  polling = true;
  if (manual) $('.refresh').classList.add('spinning');
  try {
    state = await request('state');
    offline = false;
    $('#error').hidden = true;
    const result = state.history.find(x => x.id === watching);
    if (result) {
      toast(result.message, !result.ok);
      watching = null;
    }
    render();
  } catch (e) {
    offline = true;
    $('#error').textContent = e.message + ' Refresh to retry.';
    $('#error').hidden = false;
    if (state) render();
    else $('#cards').innerHTML = '';
  } finally {
    polling = false;
    if (manual) setTimeout(() => $('.refresh').classList.remove('spinning'), 500);
    schedule();
  }
}

async function submit(data) {
  if (pending) return;
  pending = true;
  modal.close();
  render();
  try {
    const result = await request('action', data);
    watching = result.job;
  } catch (e) {
    toast(e.message, true);
  } finally {
    pending = false;
    render();
    await refresh();
  }
}
function popup(title, contents, onsubmit) {
  modal.innerHTML = `<div class="modal-title"><h2 id="modal-title">${esc(title)}</h2>
    <button type="button" class="icon" aria-label="Close dialog" data-click="close">${icon('close',19)}</button></div>
    <form>${contents}</form>`;
  modal.querySelector('form').onsubmit = e => {
    e.preventDefault();
    onsubmit?.(new FormData(e.target));
  };
  if (!modal.open) modal.showModal();
}
const actions = (label, cls = 'primary') => `<div class="actions">
    <button type="button" class="cancel" data-click="close">Cancel</button>
    <button type="submit" class="${cls}">${label}</button></div>`;

function stopModel(m) {
  popup('Stop ' + m.title + '?', `<p>Docker will stop <strong>${esc(m.name)}</strong> and release its memory.
    You can start it again with the same configuration.</p>
    ${m.requests ? '<p class="warning">Wait for active requests to finish.</p>' : ''}
    ${m.requests == null ? '<p class="warning">Request counts are unavailable. Stopping may interrupt a chat.</p>' : ''}
    ${actions('Stop model','danger')}`, () => submit({action:'stop', id:m.id}));
}
function forecastMemory(m, release = []) {
  const active = state.models.filter(other => !release.includes(other.id) &&
    (other.id === m.id || (!canStart(other) && other.status !== 'dead')));
  const total = active.reduce((sum,item) => sum + (item.budget || 0), 0);
  const available = state.gpu.available;
  const warning = total > 1 || (!release.length && !isServing(m) && available != null && budget(m) > available);
  const line = $('#forecast');
  line.classList.toggle('warning', warning);
  line.textContent = (active.every(p => p.budget) ? 'Combined memory budget after change · ' + percent(total) + '. ' : '') +
    (warning ? 'This may exceed available memory. Stop another model first.' : '');
}

function startModel(m) {
  const wake = m.status === 'sleeping';
  const verb = wake ? 'Wake' : 'Start';
  const others = state.models.filter(other => other.id !== m.id && isServing(other));
  popup(verb + ' ' + m.title, `<p>${wake ? 'Restore the weights for' : 'Load the weights for'}
    <strong>${esc(m.repo)}</strong> in <strong>${esc(m.name)}</strong>.</p>
    ${others.length ? `<p>${others.map(other => esc(other.title)).join(', ')} will keep running.</p>` : ''}
    ${!wake && (!m.started || m.started.startsWith('0001-')) ? '<p>The first start may download files and take several minutes.</p>' : ''}
    <p class="hint" id="forecast"></p>
    ${actions(verb + ' model')}`, () => submit({action:wake ? 'wake' : 'start', id:m.id}));
  forecastMemory(m);
}

function switchModel(m) {
  const peers = activePeers(m);
  const serving = isServing(m);
  const verb = m.status === 'sleeping' ? 'Wake' : 'Start';
  const title = serving ? 'Serve only ' + m.title : 'Switch to ' + m.title;
  popup(title, `<p>${serving ? 'Keep this model running and stop the selected containers.'
    : 'Select the containers to stop before loading this model. Clear all to run alongside them.'}</p>
    ${peers.map(p => `<label class="choice"><input name="release" type="checkbox" value="${p.id}" checked>
      <span>${esc(p.title)}<small>${esc(p.name)}</small></span><small>${size(budget(p))}</small></label>`).join('')}
    <p class="hint" id="forecast"></p>
    ${actions('Switch')}`, form => {
    const release = form.getAll('release');
    submit({action:release.length ? 'switch' : verb.toLowerCase(), id:m.id, release});
  });
  const forecast = () => {
    const release = new FormData(modal.querySelector('form')).getAll('release');
    forecastMemory(m, release);
    const btn = modal.querySelector('[type=submit]');
    btn.textContent = serving ? 'Stop selected' : release.length ? 'Switch model' : verb + ' model';
    btn.disabled = serving && !release.length;
  };
  modal.querySelector('form').onchange = forecast;
  forecast();
}

function chatURL(id) {
  const url = new URL(webui());
  url.searchParams.set('models', id);
  return url.href;
}
function weights(m) {
  const selected = weight(m);
  const live = m.lora_runtime && m.listed;
  const persistent = canSaveAdapter(m);
  popup('Weights for ' + m.title, `<p>Choose the model ID for new chats opened here. LoRA adapters use the running base model without restarting it.</p>
    ${m.weights.map(id => `<label class="choice"><input type="radio" name="weight" value="${esc(id)}" ${id === selected ? 'checked' : ''}>
      <span>${id === m.weights[0] ? 'Base model' : 'LoRA adapter'}<small>${esc(id)}</small></span></label>`).join('')}
    <div class="adapter-tools">
      ${persistent ? `<button type="button" class="secondary" id="save-lora">${icon('plus',15)}Add LoRA adapter</button>` : ''}
      ${live ? `<button type="button" class="secondary" id="load-lora">${icon('plus',15)}Load adapter</button>
        <button type="button" class="subtle stop" id="unload-lora" hidden>Unload selected</button>` : ''}
    </div>
    ${persistent ? '<p class="hint">Adding a startup adapter requires a restart. You can review it first.</p>' : ''}
    ${live ? '<p class="hint">Live adapters last until the server restarts. Startup adapters stay configured.</p>' : ''}
    ${!persistent && !live ? `<p class="hint">${m.lora_runtime ? 'Could not verify the adapter list. Refresh and retry.' :
        'Live loading is off. To add a startup adapter here, configure a trusted Compose file on the host.'}</p>` : ''}
    <div class="actions"><button type="button" class="cancel" data-click="close">Cancel</button>
      <button type="submit" class="subtle">Save</button>
      ${webui() ? `<a class="primary" id="open-chat" href="${esc(chatURL(selected))}" target="_blank" rel="noopener noreferrer">Open chat ${icon('external',16)}</a>` : ''}</div>`, form => {
    save(form.get('weight'));
    toast('Selected ' + form.get('weight') + ' for new chats.');
  });
  function save(id) {
    storage.save('weight.' + m.name, id);
    modal.close();
    render();
  }
  const current = () => modal.querySelector('input:checked').value;
  const update = () => {
    if ($('#open-chat')) $('#open-chat').href = chatURL(current());
    if (live) $('#unload-lora').hidden = !m.removable.includes(current());
  };
  modal.querySelector('form').onchange = update;
  if ($('#open-chat')) $('#open-chat').onclick = () => save(current());
  if (persistent) $('#save-lora').onclick = () => addStartupAdapter(m);
  if (live) {
    $('#load-lora').onclick = () => loadAdapter(m);
    $('#unload-lora').onclick = () => {
      const id = current();
      popup('Unload adapter?', `<p>Remove <strong>${esc(id)}</strong> from ${esc(m.title)} for all clients. Files stay on disk.</p>
        ${actions('Unload adapter','danger')}`, () => submit({action:'unload_lora', id:m.id, adapter:id}));
    };
  }
  update();
}
function showDetails(m) {
  const info = [
    ['Container', m.name], ['Image', m.image], ['Weights', m.repo],
    ['Model ID', weight(m)], ['API endpoint', m.endpoint && `http://${m.endpoint.join(':')}/v1`],
    ['LoRA', m.lora_rank ? `${m.lora_runtime ? 'Live loading' : 'Startup only'} · Rank ≤ ${m.lora_rank}` : 'Disabled'],
    ...(m.internal_url ? [['Open WebUI API', m.internal_url]] : []),
    ['Context', m.context && m.context.toLocaleString() + ' tokens'],
    ['Active requests', m.requests], ['Sleep mode', m.sleep_supported ? 'Available' : 'Unavailable']
  ];
  popup(m.title, `<dl>${info.map(([key,val]) => `<div><dt>${key}</dt>
    <dd>${esc(val ?? '—')}${['API endpoint','Open WebUI API','Model ID'].includes(key) && val ?
    `<button class="icon" type="button" aria-label="Copy ${key}" data-click="copy" data-copy="${esc(val)}">${icon('copy',15)}</button>` : ''}</dd></div>`).join('')}</dl>
    <p class="hint">The memory budget is set by vLLM’s GPU memory utilization flag. Actual usage varies.</p>
    ${m.ephemeral ? '<p class="warning">Auto-remove is enabled. Stop is disabled to keep the container.</p>' : ''}
    ${!m.sleep_supported ? '<p class="hint">Use Stop to release memory. Sleep needs a private, sleep-enabled vLLM server.</p>' : ''}`);
}
function toggleMenu(button, m) {
  const node = button.closest('article');
  if (node.querySelector('.menu')) return closeMenus();
  closeMenus();
  button.setAttribute('aria-expanded', 'true');
  const menu = document.createElement('div');
  menu.className = 'menu';
  menu.innerHTML = `<button data-click="details">${icon('info',17)}Model details</button>
    ${canSaveAdapter(m) ? `<button data-click="add-lora" ${state.job?'disabled':''}>${icon('plus',17)}Add LoRA adapter</button>` : ''}
    ${isServing(m) && webui() ? `<a href="${esc(chatURL(weight(m)))}" target="_blank" rel="noopener noreferrer">${icon('chat',17)}Open chat ${icon('external',14)}</a>` : ''}
    ${isServing(m) && m.internal_url && state.registration?.connected ? `<button data-click="register" ${state.job?'disabled':''}>${icon('plus',17)}Register in Open WebUI</button>` : ''}
    <button data-click="copy" data-copy="${esc(weight(m))}">${icon('copy',17)}Copy model ID</button>
    ${isServing(m) && m.sleep_supported ? `<button data-click="sleep" ${state.job?'disabled':''}>${icon('moon',17)}Sleep</button>` : ''}`;
  node.append(menu);
  menu.querySelector('button').focus({preventScroll:true});
}
function closeMenus() {
  document.querySelectorAll('.menu').forEach(menu => {
    menu.closest('article').querySelector('.more').setAttribute('aria-expanded','false');
    menu.remove();
  });
}

function activity() {
  popup('Activity', `${state?.job ? `<p class="notice">${spinning}${esc(state.job.message)}</p>` : ''}
    <ul class="log">${state?.history.map(entry => `<li class="${entry.ok?'':'error'}">
      ${icon(entry.ok ? 'check':'info')}<div>${esc(entry.message)}<time>${date(entry.time)}</time></div></li>`).join('')
      || '<p>Container actions you take in vLLM Switch will appear here.</p>'}</ul>`);
}
function settings() {
  const link = state?.registration;
  popup('Settings', `${link ? `<div class="integration">
    <div><strong>Open WebUI registration</strong>
      <span class="hint">${link.connected ? 'Connected to ' + esc(link.target) : 'Automatically add new models'}</span>
    </div>
    <button class="subtle" data-click="connect" type="button">${link.connected ? 'Manage' : 'Connect'}</button>
  </div>` : ''}
    <label class="field">Open WebUI URL
    <input type="url" name="url" placeholder="${esc(state?.webui || 'http://localhost:3000')}" value="${esc(storage.read('webui'))}">
    <span class="hint">For chat links only. Leave blank to use the detected URL.</span></label>
    <label class="field">Refresh status<select name="interval">
      ${[5, 10, 30, 0].map(n => `<option value="${n}" ${n === Number(storage.read('interval') ?? 5) ? 'selected':''}>${n ? 'Every '+n+' seconds' : 'Manually'}</option>`).join('')}
    </select></label>
    <p class="hint">These preferences and your weight selection are saved in this browser.</p>${actions('Save changes')}
    ${state?.login ? '<div class="sign-out"><button type="button" data-click="logout">Sign out</button></div>' : ''}`, form => {
    const url = form.get('url').trim();
    if (url && (!/^https?:\/\//i.test(url) || new URL(url).username || new URL(url).password)) {
      const input = modal.querySelector('input');
      input.setCustomValidity('Enter an HTTP or HTTPS address without credentials.');
      input.reportValidity();
      input.oninput = () => input.setCustomValidity('');
      return;
    }
    storage.save('webui',url);
    storage.save('interval', form.get('interval'));
    modal.close();
    if (state) render();
    schedule();
    toast('Settings saved.');
  });
}
function connect() {
  const {connected, target} = state.registration;
  popup(connected ? 'Open WebUI registration' : 'Connect Open WebUI', `
    <p>Switch will register new servers on the shared Docker network with <strong>${esc(target)}</strong> once they’re ready. Existing connections stay in place.</p>
    <label class="field">${connected ? 'Replacement' : 'Open WebUI'} admin API key
      <input type="password" name="key" autocomplete="off" placeholder="sk-…" maxlength="259" required>
        <span class="hint">In Open WebUI, go to Settings → Profile → API keys and show Secrets. Use an administrator’s API key. Switch stores it on this host.</span>
    </label>
    <p class="error" id="link-error" role="alert"></p>
    ${actions(connected ? 'Replace key' : 'Connect')}
    ${connected ? '<div class="sign-out"><button type="button" data-click="disconnect">Disconnect and forget key</button></div>' : ''}`,
    form => configureLink({key:form.get('key').trim()}));
  modal.querySelector('[name=key]').focus();
}
async function configureLink(data) {
  const form = modal.querySelector('form');
  const error = form.querySelector('#link-error');
  const btn = form.querySelector('[type=submit]');
  const label = btn.textContent;
  btn.textContent = data.disconnect ? 'Disconnecting…' : 'Checking key…';
  form.querySelectorAll('button').forEach(button => button.disabled = true);
  error.textContent = '';
  try {
    state.registration = await request('registration', data);
    if (modal.contains(form)) {
      form.reset();
      modal.close();
    }
    toast(data.disconnect ? 'Disconnected. Existing Open WebUI connections are unchanged.' : 'Open WebUI connected.');
    await refresh();
  } catch (e) {
    error.textContent = e.message;
    form.querySelectorAll('button').forEach(button => button.disabled = false);
    btn.textContent = label;
    if (!modal.open || !modal.contains(form)) toast(e.message, true);
  }
}
function adapterPicker(form, model = null, persistent = false) {
  const host = form.querySelector('#adapters');
  const addButton = form.querySelector('#add-adapter');
  const base = () => model ? model.repo : form.elements.repo.value.trim();
  const library = model && !model.lora_local ? Promise.resolve([]) :
    request('adapters').then(result => result.adapters).catch(() => {
      host.querySelector('.library-error').hidden = false;
      return [];
    });
  const rows = new Map();
  function addRow() {
    const row = document.createElement('section');
    row.className = 'adapter-editor';
    row.innerHTML = `<div class="adapter-head"><strong>LoRA adapter</strong>
      ${model ? '' : `<button type="button" class="icon" aria-label="Remove adapter">${icon('close',17)}</button>`}</div>
      <label class="field">Source<select class="source"><option value="">Hugging Face repository</option></select></label>
      <div class="repo-check"><label class="field">Public adapter ID<input placeholder="owner/adapter" autocomplete="off" required maxlength="193"></label>
        <button type="button" class="secondary">Check</button></div>
      <p class="hint adapter-meta" role="status">Check the repository to see its base model and rank.</p>
      <label class="field">Served adapter ID<input class="adapter-name" placeholder="my-adapter" autocomplete="off" maxlength="96" pattern="[A-Za-z0-9][A-Za-z0-9_.\\-]*" required></label>
      <label class="choice mismatch" hidden><input type="checkbox"><span>I've checked compatibility with this base model.</span></label>`;
    host.append(row);
    const source = row.querySelector('select');
    const group = row.querySelector('.repo-check');
    const repo = group.querySelector('input');
    const check = group.querySelector('button');
    const info = row.querySelector('.adapter-meta');
    const name = row.querySelector('.adapter-name');
    const mismatch = row.querySelector('.mismatch');
    const confirm = mismatch.querySelector('input');
    let adapter, typed = false;
    const value = () => source.value || repo.value.trim();
    const update = (item, error = '') => {
      adapter = item;
      const tooLarge = item && model && !persistent && item.rank > model.lora_rank;
      const different = item && (!item.base || item.base.toLowerCase() !== base().toLowerCase());
      mismatch.hidden = !(different && base() && !tooLarge);
      confirm.required = !mismatch.hidden;
      confirm.checked = false;
      if (!typed) name.value = value().split('/').pop().replace(/[^a-zA-Z0-9_.-]/g,'-');
      info.classList.toggle('warning', !!(error || tooLarge || different));
      info.textContent = error || (item ? `Rank ${item.rank} · ${item.base || 'Unknown base model'}` +
        (tooLarge ? ` · Server limit is ${model.lora_rank}.` : different && base() ? ' · Check base model.' : '')
        : 'Check the repository to see its base model and rank.');
      source.setCustomValidity(tooLarge ? 'Adapter rank exceeds the server limit.' : '');
      repo.setCustomValidity(item ? '' : 'Check the repository before continuing.');
    };
    name.oninput = () => typed = true;
    repo.oninput = () => update(null);
    library.then(items => {
      for (const item of items) source.add(new Option('Local · ' + item.source, item.source));
      source.onchange = () => {
        group.hidden = repo.disabled = !!source.value;
        typed = false;
        update(items.find(item => item.source === source.value));
      };
    });
    check.onclick = async () => {
      const id = value();
      if (id.split('/').length !== 2) {
        update(null, 'Enter a public adapter ID in owner/repository format.');
        repo.focus();
        return;
      }
      check.disabled = true;
      info.textContent = 'Checking Hugging Face…';
      try {
        const item = await request('adapters/inspect', {source:id});
        if (!source.value && id === value()) update(item);
      } catch (e) {
        if (!source.value && id === value()) update(null, e.message);
      } finally { check.disabled = false; }
    };
    repo.onkeydown = e => {
      if (e.key === 'Enter') { e.preventDefault(); check.click(); }
    };
    if (!model) row.querySelector('.icon').onclick = () => {
      rows.delete(row);
      row.remove();
      addButton.hidden = false;
    };
    rows.set(row, {
      recheck: () => update(adapter),
      data: () => ({source:value(), name:name.value.trim(), confirmBase:confirm.checked})
    });
    update(null);
    if (addButton) addButton.hidden = rows.size >= 8;
    source.focus();
  }
  if (model) addRow();
  else {
    addButton.onclick = addRow;
    form.elements.repo.addEventListener('input', () => rows.forEach(row => row.recheck()));
  }
  return () => Array.from(rows.values(), row => row.data());
}

const adapterFields = `<div id="adapters"><p class="hint warning library-error" hidden>Local library unavailable. Check the directory on the host.</p></div>`;

function loadAdapter(m) {
  popup('Load LoRA adapter', `<p>Load into <strong>${esc(m.title)}</strong> for all clients until restart. This server supports rank up to ${m.lora_rank}.</p>
    ${adapterFields}
    <p class="hint">Only load adapters you trust. ${m.lora_local ? '' : 'Local files require the shared library mounted at /adapters.'}</p>
    ${actions('Load adapter')}`, () => submit({action:'load_lora', id:m.id, adapter:read()[0]}));
  const read = adapterPicker(modal.querySelector('form'), m);
}

function addStartupAdapter(m) {
  popup('Add LoRA adapter', `<p>Keep the current weights on <strong>${esc(m.title)}</strong> and add an adapter to its startup configuration.</p>
    ${adapterFields}
    <p class="hint">Only use trusted adapters. ${m.lora_local ? '' : 'Local files require the shared library mounted at /adapters.'}</p>
    <p class="warning" role="alert"></p>
    ${actions('Review changes')}`, async () => {
    const adapter = read()[0];
    const button = form.querySelector('[type=submit]');
    const error = form.querySelector('[role=alert]');
    button.disabled = true;
    button.textContent = 'Checking…';
    error.textContent = '';
    try {
      const confirmation = await request('adapters/preview', {id:m.id, adapter});
      if (!modal.open || !modal.contains(form)) return;
      const {restart, rank, rankLimit, count, keepEnvironment} = confirmation;
      const busy = restart && modelById(m.id)?.requests !== 0;
      popup(restart ? 'Restart ' + m.title + '?' : 'Update ' + m.title + '?',
        `<p>Save the new adapter in Compose and recreate only <strong>${esc(m.name)}</strong>. Other containers keep running.</p>
         <dl><div><dt>Source</dt><dd>${esc(adapter.source)}</dd></div>
           <div><dt>Served ID</dt><dd>${esc(adapter.name)}</dd></div>
           <div><dt>Rank</dt><dd>${rank} · Limit ${rankLimit}</dd></div>
           <div><dt>Startup adapters</dt><dd>${count}</dd></div></dl>
         <p class="warning">${restart ? 'This model will be unavailable while it reloads. New weights can increase memory use.' :
           'This model will stay stopped. The adapter will load on the next start.'}</p>
         <p class="hint">Mounted data stays in place. Files saved only inside this container will be lost.</p>
         ${busy ? '<p class="warning">Restart requires zero active requests and available request metrics.</p>' : ''}
         ${keepEnvironment ? '<p class="hint">Pending environment edits will stay in Compose. The container will keep its current settings.</p>' : ''}
         ${actions(restart ? 'Save and restart' : 'Save and keep stopped')}`,
        () => submit({action:'save_lora', id:m.id, adapter, confirmation}));
    } catch (e) {
      error.textContent = e.message;
      button.disabled = false;
      button.textContent = 'Review changes';
    }
  });
  const form = modal.querySelector('form');
  const read = adapterPicker(form, m, true);
}

async function add() {
  popup('Add model', '<p>Looking for local vLLM images…</p>');
  const {images} = await request('images');
  if (!modal.open || $('#modal-title').textContent !== 'Add model') return;
  if (!images.length) return popup('Add model', '<p>No local vllm/vllm-openai images found. Install a tagged image in Docker to create a container.</p>');
  let port = 8000;
  while (state.models.some(m => m.endpoint?.[1] === port)) port++;
  const automatic = state.registration?.connected;
  popup('Add model', `<p>Create a stopped vLLM container. Weights download on first start.</p>
    <label class="field">Hugging Face model ID<input name="repo" required maxlength="193" placeholder="owner/model" autocomplete="off"></label>
    <label class="field">Container name<input name="name" required maxlength="63" pattern="[a-z0-9][a-z0-9_\\-]*" placeholder="vllm-model"></label>
    <label class="field">Local image<select name="image">${images.map(i => `<option>${esc(i)}</option>`).join('')}</select></label>
    <div class="pair">
      <label class="field">Memory budget (%)<input type="number" name="budget" value="30" min="1" max="100" required></label>
      <label class="field">Host port<input type="number" name="port" value="${port}" min="1024" max="65535" required></label>
    </div>
    <label class="field">Context window (tokens)<input type="number" name="context" value="32768" min="128" max="2097152" required></label>
    ${adapterFields}
    <button type="button" class="secondary" id="add-adapter">${icon('plus',16)}Add LoRA adapter</button>
    <p class="hint adapter-note">These adapters load at every start and can increase memory use. Only use sources you trust.</p>
    ${state.network ? `<label class="choice"><input name="network" type="checkbox" value="${esc(state.network)}" ${automatic ? 'checked' : ''}>
      <span>${automatic ? 'Register in Open WebUI on start' : 'Join the Open WebUI network'}<small>${esc(state.network)}</small></span></label>
      <label id="key-field" class="field" ${automatic ? '' : 'hidden'}>New vLLM API key${automatic ? ' (optional)' : ''}
        <input type="password" name="apiKey" autocomplete="new-password" minlength="16" maxlength="256" ${automatic ? 'placeholder="Generate automatically"' : 'placeholder="At least 16 characters" disabled required'}>
        <span class="hint">${automatic ? 'Switch will send this model’s key directly to Open WebUI.' : 'Use this key when adding the endpoint from Model details to Open WebUI.'}</span>
      </label>` : ''}
    ${state.registration && !automatic ? '<p class="hint">Connect Open WebUI in Settings to register new models automatically.</p>' : ''}
    <p class="hint">For public safetensors models. The host port binds to 127.0.0.1. Existing Docker containers are detected automatically.</p>
    ${actions('Add model')}`, form => {
    const data = Object.fromEntries(form);
    data.adapters = readAdapters();
    for (const k of ['port','budget','context']) data[k] = Number(data[k]);
    submit({action:'create',...data});
  });
  const inputs = modal.querySelector('form').elements;
  const readAdapters = adapterPicker(modal.querySelector('form'));
  if (inputs.network) inputs.network.onchange = () => {
    $('#key-field').hidden = inputs.apiKey.disabled = !inputs.network.checked;
  };
  let typed = false;
  inputs.namedItem('name').oninput = () => typed = true;
  inputs.repo.oninput = e => {
    if (!typed) inputs.namedItem('name').value = ('vllm-' + e.target.value.split('/').pop().toLowerCase().replace(/[^a-z0-9]+/g,'-')).slice(0,63);
  };
  inputs.repo.focus();
}

document.addEventListener('click', async e => {
  const btn = e.target.closest('[data-click]');
  const action = btn?.dataset.click;
  const m = modelById(btn?.closest('article')?.dataset.id);
  if (action !== 'more') closeMenus();
  try {
    switch (action) {
      case 'refresh': await refresh(true); break;
      case 'activity': activity(); break;
      case 'settings': settings(); break;
      case 'connect': connect(); break;
      case 'disconnect': await configureLink({disconnect:true}); break;
      case 'register':
        popup('Register in Open WebUI?', `<p>Verify <strong>${esc(m.title)}</strong> with ${esc(state.registration.target)} and add its model endpoint and key if missing.</p>${actions('Register')}`, () => submit({action:'register',id:m.id}));
        break;
      case 'logout':
        await request('logout', {});
        location.replace('/');
        break;
      case 'close': modal.close(); break;
      case 'dismiss': $('#toast').hidden = true; break;
      case 'more': toggleMenu(btn, m); break;
      case 'details': showDetails(m); break;
      case 'stop': stopModel(m); break;
      case 'start': startModel(m); break;
      case 'switch': switchModel(m); break;
      case 'weights': weights(m); break;
      case 'add-lora': addStartupAdapter(m); break;
      case 'add': await add(); break;
      case 'sleep':
        popup('Sleep ' + m.title + '?', `<p>Offload weights to CPU memory and discard the KV cache. On shared memory hardware, the weights still use system memory.</p>${actions('Sleep')}`,
          () => submit({action:'sleep', id:m.id}));
        break;
      case 'copy':
        await navigator.clipboard.writeText(btn.dataset.copy);
        if (modal.open) btn.innerHTML = icon('check',15);
        else toast('Model ID copied.');
        break;
      case 'abort': {
        const id = state.job?.id;
        popup('Cancel loading?', `<p>The loading container will stop. If this was a switch, the previous containers will restart.</p>${actions('Cancel load','danger')}`,
          async () => {
            modal.close();
            try { await request('cancel',{id}); }
            catch (e) { toast(e.message, true); }
          });
        break;
      }
    }
  } catch (e) {
    modal.close();
    toast(e.message, true);
  }
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && $('.menu')) {
    $('.more[aria-expanded=true]')?.focus();
    closeMenus();
  }
});
modal.addEventListener('click', e => {
  if (e.target === modal && !modal.matches(':hover')) modal.close();
});
modal.addEventListener('close', () => {
  for (const field of modal.querySelectorAll('input[type=password]')) field.value = '';
});
document.addEventListener('visibilitychange', () => document.hidden ? clearTimeout(poll) : refresh());
small.addEventListener('change', () => state && showHardware(state.gpu));
refresh();
