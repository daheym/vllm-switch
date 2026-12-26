import { icon, artwork } from './icons.js';

const $ = selector => document.querySelector(selector);
const esc = text => String(text ?? '').replace(/[&<>"']/g, ch =>
  ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'})[ch]);
const spinning = '<span class="spinner"></span>';
const modal = $('#modal');
const storage = {
  read: key => localStorage.getItem('switch.' + key),
  save: (key, value) => localStorage.setItem('switch.' + key, value),
  remove: key => localStorage.removeItem('switch.' + key)
};
const small = matchMedia('(max-width: 700px)');
const isServing = m => m.status === 'serving';
const canManage = m => !m.ephemeral && (m.compose_service ? state.login : m.managed && !state.restricted);
const isStopped = m => ['stopped', 'failed'].includes(m.status);
const canSaveAdapter = m => state?.login && m.compose_service && !m.ephemeral &&
  (m.status === 'stopped' || isServing(m));
const canStart = m => ['stopped', 'failed', 'sleeping'].includes(m.status);
const canStop = m => !['stopped', 'failed', 'dead', 'paused'].includes(m.status) && !m.ephemeral && !m.unverified;
const modelById = id => state?.models.find(m => m.id === id);
const activePeers = m => state.models.filter(peer => peer.id !== m.id && isServing(peer) && canStop(peer));
const webui = () => storage.read('webui') || state?.webui || '';
const weight = m => m.weights.find(w => w === storage.read('weight.' + m.name)) || m.weights[0];
const weightLabel = (m, id) => id === m.weights[0] ? 'Base model' : id;
const size = n => n == null ? '—' : n.toFixed(1) + ' GiB';
const accessLabels = {local:'Localhost only', lan:'LAN with API key', webui:'Open WebUI network'};
const percent = n => Math.round(n * 100) + '%';
const budget = m => m.budget && state.gpu.total && state.gpu.kind !== 'System memory'
  ? m.budget * state.gpu.total : null;
const date = seconds => new Date(seconds * 1000).toLocaleString(undefined,
  {month:'short', day:'numeric', hour:'numeric', minute:'2-digit', second:'2-digit'});
const statusLabel = {serving:'Serving', running:'Running', loading:'Loading', stopped:'Stopped',
  sleeping:'Sleeping', failed:'Failed', restarting:'Restarting', dead:'Unavailable', paused:'Paused'};
let state, poll, watching, deleting, messageTimer, pending = false, polling = false, offline = false;

// Keep the full inventory for memory forecasts, peer selection and all actions.
// Only the cards are grouped. An explicit choice lasts until the page is reloaded.
const selectedVariants = new Map();
const modelName = value => String(value || '').split('/').filter(Boolean).pop()
  ?.replace(/^vllm[-_]/i, '').replace(/[-_:\s]+/g, ' ').trim() || '';
const variantToken = /^(?:\d+(?:\.\d+)?[bm]|(?:nv|mx)?fp(?:4|8|16|32)|bf16|int[48]|awq|gptq|gguf|i?q[2-8]|\d+bit)$/i;

function suggestedFamily(m) {
  for (const name of [modelName(m.repo), modelName(m.alias)]) {
    const parts = name.split(' ');
    const index = parts.findIndex(part => variantToken.test(part));
    if (index > 0) return parts.slice(0, index).join(' ');
  }
  return '';
}

function modelGroups(models) {
  const groups = new Map();
  const suggestions = models.map(suggestedFamily);
  // An unsuffixed base (e.g. Qwen4) can join Qwen4-AWQ. Identical repository
  // names alone are not evidence of variants.
  const known = new Set(suggestions.filter(Boolean).map(name => name.toLowerCase()));
  models.forEach((m, i) => {
    const automatic = suggestions[i] || [modelName(m.repo), modelName(m.alias)]
      .find(name => known.has(name.toLowerCase())) || '';
    const name = storage.read('family.' + m.name) ?? automatic;
    const key = name.toLowerCase() || m;
    if (!groups.has(key)) groups.set(key, {name, members:[]});
    groups.get(key).members.push(m);
  });
  return [...groups.values()];
}

function displayedVariant({name, members}) {
  const selected = selectedVariants.get(name.toLowerCase());
  return members.find(m => m.name === selected) || members.find(isServing) ||
    members.find(m => ['running', 'loading', 'restarting', 'sleeping'].includes(m.status)) || members[0];
}

const groupFor = m => modelGroups(state.models).find(group => group.members.includes(m));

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
  const hasMemory = total > 0 && available != null;
  const count = small.matches || (hasMemory && util != null) ? 52 : 108;
  const amount = total - available;
  const meter = (label, value, text) => {
    const ticks = percent => Math.round(count * percent / 100);
    const lit = ticks(value);
    // Check the reading too, so rounding a partial tick never warns early.
    const start = limit => value >= limit ? ticks(limit) - 1 : count;
    const warm = start(80), hot = start(90);
    const segments = Array.from({length:count}, (_, i) => {
      if (i >= lit) return '<i></i>';
      if (i >= hot) return '<i class="lit hot"></i>';
      if (i >= warm) return '<i class="lit warm"></i>';
      return '<i class="lit"></i>';
    });
    return `<div class="meter" role="meter" aria-label="${esc(label)}" aria-valuenow="${Math.round(value)}"
        aria-valuetext="${esc(text)}">
      ${segments.join('')}
    </div>`;
  };
  const sensor = (key, label) => `<span class="sensor">${icon(key,16)}${esc(label)}</span>`;
  const node = $('#hardware');
  node.hidden = !name && !hasMemory && util == null;
  node.innerHTML = `<div class="hardware-head">
    <h2>${icon('chip',21)}${esc(name || state.host)}</h2>
    <div class="sensors">
      ${hasMemory ? `<span class="available">${size(available)} available</span>` : ''}
      ${temp == null ? '' : sensor('temp', temp+'°C')}
      ${power == null ? '' : sensor('bolt', Math.round(power)+' W')}
    </div>
    </div>
    <div class="gauges">
      ${hasMemory ? `<div>
        ${meter(kind+' used', amount / total * 100, size(amount)+' of '+size(total))}
        <div class="bar-labels">${sensor('memory', kind)}
          <span><b>${size(amount)}</b> <span class="slash">/</span> ${size(total)}</span></div>
      </div>` : ''}
      ${util == null ? '' : `<div class="utilization">
        ${meter('GPU utilization', util, util+'%')}
        <div class="bar-labels">${sensor('pulse', 'GPU utilization')}<b>${util}%</b></div>
      </div>`}
    </div>`;
}

const requestLabel = requests => requests > 0 ? `· ${requests} active` : '';

function statusBadge(m) {
  return `<span class="status ${esc(m.status)}"><i class="dot"></i>${esc(statusLabel[m.status] || m.status)}
    <span class="requests">${requestLabel(m.requests)}</span></span>`;
}

function linked(m, p) {
  return m.id !== p.id && (m.variant_of || m.name) === (p.variant_of || p.name);
}

function availableVariants(m) {
  const existing = state.models.filter(p => p.variant_of === m.name);
  const choices = existing.some(p => !p.fixed_profile) ? {} : {...state.profiles};
  for (const [profile, title] of Object.entries(state.tuned_profiles || {})) {
    if (!existing.some(p => p.profile === profile)) choices[profile] = title;
  }
  return choices;
}

const unverifiedPeer = m => state.models.find(p => p.unverified && linked(m, p) && !isStopped(p)) ||
  state.models.find(p => p.unverified && linked(m, p));

function card(m, group, art) {
  const title = esc(m.title);
  const grouped = group.members.length > 1;
  const serving = isServing(m);
  const peers = activePeers(m);
  const peer = unverifiedPeer(m);
  const blocked = m.unverified || (peer && !isStopped(peer));
  const disabled = state.job || pending || offline ? 'disabled' : '';
  const context = m.context && m.context % 1024 === 0 ? (m.context / 1024) + 'K' : m.context?.toLocaleString();
  const buttons = [];
  if (serving && peers.length) {
    buttons.push(`<button data-click="switch" class="secondary" ${disabled}>${icon('swap',17)}Serve only</button>`);
  } else if (serving && webui()) {
    buttons.push(`<a class="secondary" href="${esc(chatURL(weight(m)))}" target="_blank" rel="noopener noreferrer">${icon('chat',16)}Open chat</a>`);
  } else if (canStart(m) && !blocked) {
    const verb = m.status === 'sleeping' ? 'Wake' : 'Start';
    if (!peers.some(p => linked(m, p))) buttons.push(`<button data-click="start" class="primary" title="${verb} without stopping other models" ${disabled}>${icon('play',17)}${verb}</button>`);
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
      ${art}
      <div class="card-top">
        ${grouped ? `<button class="variants" data-click="variants" aria-haspopup="dialog">
          ${icon('layers',16)}<strong>${esc(group.name)}</strong>
          <span>${group.members.length} variants · ${group.members.filter(isServing).length} serving</span>
          ${icon('down',15)}</button>` : statusBadge(m)}
        <button class="icon more" aria-label="${title} options" aria-expanded="false" data-click="more">${icon('dots',21)}</button>
      </div>
      <div class="card-title"><h2 title="${title}">${title}</h2>${grouped ? statusBadge(m) : ''}</div>
      <div class="container">${icon('cube',15)}<span title="${esc(m.name)}">${esc(/^vllm[-_]/i.test(m.name) ? m.repo : m.name)}</span>${m.endpoint ? `<span>·</span><span>:${m.endpoint[1]}</span>` : ''}</div>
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
      ${m.unverified || peer ? '<p class="warning">GB10 engine is read-only. Restore its approved image pin on the host.</p>' : ''}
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
  const groups = modelGroups(models);
  const visible = groups.map(displayedVariant);
  const ids = new Set(visible.map(m => m.id));
  for (const child of [...cards.children]) {
    if (!ids.has(child.dataset.id)) child.remove();
  }
  visible.forEach((m, i) => {
    const group = groups[i];
    let node = document.getElementById('card-' + m.id);
    if (!node) {
      node = document.createElement('article');
      node.dataset.id = m.id;
      node.id = 'card-' + m.id;
    }
    if (cards.children[i] !== node) cards.insertBefore(node, cards.children[i] || null);
    const hue = i % 6;
    // Keep the artwork in place as the request count changes.
    const {requests, ...details} = m;
    node.toggleAttribute('data-busy', !offline && isServing(m) && requests > 0);
    const key = JSON.stringify([details, hue, group.name, group.members.length, group.members.filter(isServing).length,
      activePeers(m).length, unverifiedPeer(m)?.status, gpu.total, !!job, pending, offline, storage.read('weight.'+m.name), webui(), state.registration]);
    if (node.renderKey === key || node.querySelector('.menu')) {
      const count = node.querySelector('.requests');
      const label = requestLabel(requests);
      if (count.textContent !== label) count.textContent = label;
      return;
    }
    const focus = node.contains(document.activeElement) && document.activeElement.dataset.click;
    node.className = 'card' + (isServing(m) ? '' : ' off');
    node.dataset.hue = hue;
    const {svg, phase} = artwork(m.name);
    node.style.setProperty('--wave-start', phase + 'deg');
    node.innerHTML = card(m, group, svg);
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
    if (deleting) {
      const finished = state.history.find(x => x.id === deleting.job);
      if (finished && !state.models.some(m => m.name === deleting.name)) {
        storage.remove('family.' + deleting.name);
        storage.remove('weight.' + deleting.name);
        for (const [family, name] of selectedVariants) {
          if (name === deleting.name) selectedVariants.delete(family);
        }
      }
      if (finished) deleting = null;
    }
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
    // Wait for the first inventory so the dialog includes host settings.
    // Browser preferences remain available if the inventory request fails.
    $('[data-click=settings]').disabled = false;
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
    if (data.confirmName) deleting = {job:result.job, name:data.confirmName};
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
  const overLimit = !isServing(m) && state.budget_limit && total * 100 > state.budget_limit + 1e-6;
  const warning = !!overLimit || total > 1 || (!release.length && !isServing(m) && available != null && budget(m) > available);
  const line = $('#forecast');
  line.classList.toggle('warning', warning);
  line.textContent = (active.every(p => p.budget) ? 'Combined memory budget after change · ' + percent(total) + '. ' : '') +
    (overLimit ? 'This host allows ' + state.budget_limit + '%. Use Switch to stop another model or reduce the budget.' :
      warning ? 'This may exceed available memory. Stop another model first.' : '');
  return !!overLimit;
}

function startModel(m) {
  const wake = m.status === 'sleeping';
  const verb = wake ? 'Wake' : 'Start';
  const others = state.models.filter(other => other.id !== m.id && isServing(other));
  popup(verb + ' ' + m.title, `<p>${wake ? 'Restore the weights for' : 'Load the weights for'}
    <strong>${esc(m.repo)}</strong> in <strong>${esc(m.name)}</strong>.</p>
    ${others.length ? `<p>${others.map(other => esc(other.title)).join(', ')} will keep running.</p>` : ''}
    ${!wake && m.offline ? '<p>This model uses cached files only. Missing files will stop startup.</p>' :
      !wake && (!m.started || m.started.startsWith('0001-')) ? '<p>The first start may download files and take several minutes.</p>' : ''}
    <p class="hint" id="forecast"></p>
    ${actions(verb + ' model')}`, () => submit({action:wake ? 'wake' : 'start', id:m.id}));
  modal.querySelector('[type=submit]').disabled = forecastMemory(m);
}

function switchModel(m) {
  const peers = activePeers(m);
  const serving = isServing(m);
  const {members} = groupFor(m);
  const replacingVariant = !serving && members.some(isServing);
  const verb = m.status === 'sleeping' ? 'Wake' : 'Start';
  const title = serving ? 'Serve only ' + m.title : 'Switch to ' + m.title;
  const shared = peers.some(p => linked(m, p));
  popup(title, `${members.length > 1 ? `<p><strong>${esc(m.name)}</strong> · ${esc(m.repo)}</p>` : ''}
    <p>${serving ? 'Keep this model running and stop the selected containers.'
    : shared ? 'Stop the other variant to reuse its API port, model ID and Open WebUI connection.' : 'Select the containers to stop before loading this model. Clear all to run alongside them.'}</p>
    ${peers.map(p => `<label class="choice"><input name="release" type="checkbox" value="${p.id}"
      ${!replacingVariant || members.includes(p) || linked(m,p) ? 'checked' : ''} ${linked(m,p) ? 'required' : ''}>
      <span>${esc(p.title)}<small>${esc(p.name)}</small></span><small>${size(budget(p))}</small></label>`).join('')}
    <p class="hint" id="forecast"></p>
    ${actions('Switch')}`, form => {
    const release = form.getAll('release');
    submit({action:release.length ? 'switch' : verb.toLowerCase(), id:m.id, release});
  });
  const forecast = () => {
    const release = new FormData(modal.querySelector('form')).getAll('release');
    const overLimit = forecastMemory(m, release);
    const btn = modal.querySelector('[type=submit]');
    btn.textContent = serving ? 'Stop selected' : release.length ? 'Switch model' : verb + ' model';
    btn.disabled = overLimit || (serving && !release.length) || peers.some(p => linked(m,p) && !release.includes(p.id));
  };
  modal.querySelector('form').onchange = forecast;
  forecast();
}

function variants(m) {
  const {name, members} = groupFor(m);
  popup(name + ' variants', `<p>View a variant without starting or stopping any models.</p>
    ${members.map(item => `<button type="button" class="choice variant" aria-pressed="${item === m}" data-variant="${esc(item.id)}">
      <strong>${item === m ? icon('check',16) : ''}${esc(item.title)}</strong>${statusBadge(item)}
      <small>${esc(item.repo)}</small>
      <small>${esc(item.name)}${item.budget ? ' · ' + (budget(item) ? size(budget(item)) : percent(item.budget)) : ''}</small>
    </button>`).join('')}`);
  modal.querySelector('[aria-pressed=true]').focus();
  modal.querySelector('form').onclick = e => {
    const button = e.target.closest('[data-variant]');
    if (!button) return;
    const item = modelById(button.dataset.variant);
    modal.close();
    if (!item || groupFor(item).name.toLowerCase() !== name.toLowerCase()) {
      return toast('The model family changed. Review the available variants.', true);
    }
    selectedVariants.set(name.toLowerCase(), item.name);
    render();
    document.getElementById('card-' + item.id)?.querySelector('.variants')?.focus({preventScroll:true});
  };
}

function editFamily(m) {
  const key = 'family.' + m.name;
  const saved = storage.read(key);
  const names = modelGroups(state.models).map(group => group.name).filter(Boolean);
  popup('Model family', `<p>Give related models the same family name to share one card in this browser.</p>
    <label class="field">Family name for ${esc(m.name)}
      <input name="family" list="families" maxlength="96" value="${esc(saved)}"
        placeholder="${esc(suggestedFamily(m) || 'e.g. Qwen4')}" autocomplete="off">
      <datalist id="families">${names.map(name => `<option value="${esc(name)}"></option>`).join('')}</datalist>
      <span class="hint">Leave blank to group automatically by model name.</span>
    </label>
    <label class="choice"><input type="checkbox" name="separate" ${saved === '' ? 'checked' : ''}>
      <span>Show this model separately</span></label>
    ${actions('Save changes')}`, form => {
    const name = form.get('family')?.trim();
    if (form.has('separate')) storage.save(key, '');
    else if (name) storage.save(key, name);
    else storage.remove(key);
    modal.close();
    render();
    toast(form.has('separate') ? 'Model shown separately.' :
      name ? `Saved ${name} as the family for ${m.title}.` : 'Automatic grouping restored.');
  });
  const {family, separate} = modal.querySelector('form').elements;
  separate.onchange = () => family.disabled = separate.checked;
  separate.onchange();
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
async function reasoningPresets(m) {
  popup('Reasoning presets', '<p>Checking the provider and current Open WebUI settings…</p>');
  const loading = modal.querySelector('form');
  let preview;
  try {
    preview = await request('reasoning/preview', {id:m.id});
  } catch (e) {
    if (modal.open && modal.contains(loading))
      popup('Reasoning presets', `<p class="warning">${esc(e.message)}</p>`);
    return;
  }
  if (!modal.open || !modal.contains(loading)) return;
  const {menu, installed, revision, otherControls} = preview;
  const keys = Object.keys(menu.options);
  const effort = params => params.reasoning_effort ?? (params.chat_template_kwargs?.enable_thinking ? 'on' : 'off');
  const title = installed ? 'Update presets' : 'Publish presets';
  popup('Reasoning presets', `<p>${installed ? 'Edit the existing' : 'Add a'} reasoning menu for
      <strong>${esc(m.title)}</strong> in Open WebUI. It uses the running model without a restart.</p>
    <div class="preset-list">
      <div class="preset-line"><strong>Default</strong><strong>Chat label</strong><strong>Effort</strong></div>
      ${keys.map(key => `<div class="preset-line">
        <input type="radio" name="default" value="${esc(key)}" aria-label="Default to ${esc(key)}" ${menu.default === key ? 'checked':''}>
        <input name="label-${esc(key)}" aria-label="Label for ${esc(key)}" required maxlength="32" value="${esc(menu.options[key].label)}">
        <code>${esc(effort(menu.options[key].params))}</code>
      </div>`).join('')}
    </div>
    <p class="hint">All users of this base model see the menu. Previously selected options keep their IDs.
      ${otherControls ? `Keeps ${otherControls} other control(s), ` : 'Keeps '}prompts, model settings and access grants.</p>
    <p role="alert" class="warning"></p>
    ${actions(title)}`, fields => {
      const labels = Object.fromEntries(keys.map(k => [k, fields.get('label-'+k).trim()]));
      if (Object.values(labels).some(v => !v) || new Set(Object.values(labels).map(v => v.toLowerCase())).size !== keys.length) {
        modal.querySelector('[role=alert]').textContent = keys.length === 2 ? 'Enter two different labels.' : 'Enter three different labels.';
        return;
      }
      submit({action:'reasoning', id:m.id, revision, default:fields.get('default'), labels});
    });
}

function renameModel(m) {
  const canSync = isServing(m) && m.internal_url && m.has_key && m.listed &&
    state.registration?.connected && m.weights.includes(m.alias);
  popup('Rename model', `<label class="field">Display name
      <input name="displayName" maxlength="96" autocomplete="off" placeholder="${esc(m.default_title)}"
        value="${esc(m.title)}">
    </label>
    <p class="hint">Leave blank to use ${esc(m.default_title)}. This changes the name in Switch for all browsers without restarting the server.</p>
    ${canSync ? `<label class="choice"><input type="checkbox" name="openWebUI">
      <span>Also update Open WebUI<small>Change the display name of the base model for all users. Adapter names stay the same.</small></span></label>` :
      m.internal_url && state.registration?.connected ? '<p class="hint">You can also update Open WebUI once the model is serving and registered.</p>' : ''}
    <p>API clients keep using <strong>${esc(m.alias)}</strong>.</p>
    ${actions('Save name')}`, fields => submit({
      action:'rename', id:m.id, displayName:fields.get('displayName').trim(), openWebUI:fields.has('openWebUI')
    }));
  modal.querySelector('[name=displayName]').select();
}

// Pi model URLs override the provider, which may use a local SSH tunnel.
// Leave routing and credentials on the provider for every model.
function piModelJSON(m) {
  const id = weight(m);
  const entry = {id, name:id === m.alias ? m.title : `${m.title} · ${id}`};
  if (Number.isInteger(m.context) && m.context > 0) entry.contextWindow = m.context;
  if (m.profile?.startsWith('nemochonk')) {
    entry.input = ['text', 'image'];
    entry.reasoning = true;
    // Mistral 5 accepts low, high and max. Pi hides levels mapped to null.
    entry.thinkingLevelMap = {off:null, minimal:null, medium:null, max:'max'};
  }
  return JSON.stringify(entry, null, 2);
}

const piPreview = json => `<textarea class="pi-json" aria-label="Pi model JSON" readonly spellcheck="false">${esc(json)}</textarea>
  <p class="hint">Add or replace this entry in your Open WebUI provider’s models array in Pi’s models.json.
    Set baseUrl, api and your key once on the provider. Run /model to reload.</p>`;

async function copyPi(button) {
  const json = button.dataset.copy;
  try {
    await navigator.clipboard.writeText(json);
    if (modal.open) button.innerHTML = icon('check', 16) + 'Copied';
    else toast('Pi model copied. Add or replace it in your Open WebUI provider’s models array.');
  } catch {
    popup('Copy Pi JSON', `<p>Clipboard access is unavailable. Copy the selected JSON manually.</p>
      ${piPreview(json)}<div class="actions"><button type="button" class="secondary" data-click="close">Done</button></div>`);
    modal.querySelector('.pi-json').select();
  }
}

function showDetails(m) {
  const pi = piModelJSON(m);
  const info = [
    ['Container', m.name], ['Image', m.image], ['Weights', m.repo],
    ...(m.profile?.startsWith('nemochonk') ? [['Launch profile', state.profiles?.[m.profile] || state.tuned_profiles?.[m.profile] || (m.unverified ? m.profile : 'Mistral · NemoChonk Nano')]] : []),
    ...(state.tool_profiles?.[m.profile] && m.profile !== 'nemochonk' ? [['Launch profile', state.tool_profiles[m.profile].title]] : []),
    ...(m.profile === 'tools' ? [['Tool parser', m.tool_parser], ['Reasoning parser', m.reasoning_parser || 'Off']] : []),
    ...(m.draft_tokens ? [['MTP draft tokens', m.fixed_profile ? '2 for 1–4 chats, 1 for 5–10' : m.draft_tokens], ['Batch token limit', m.batch_tokens.toLocaleString()]] : []),
    ['Docker restart', m.restart_policy || 'no'],
    ['Hugging Face', m.offline ? 'Cached files only' : 'Downloads allowed'],
    ...(m.variant_of ? [['Shares endpoint with', m.variant_of]] : []),
    ['Model ID', weight(m)],
    ...(m.access ? [['API access', accessLabels[m.access]]] : []),
    ['API endpoint', m.endpoint && `http://${m.endpoint.join(':')}/v1`],
    ['LoRA', m.lora_rank ? `${m.lora_runtime ? 'Live loading' : 'Startup only'} · Rank ≤ ${m.lora_rank}` : 'Disabled'],
    ...(m.internal_url ? [['Open WebUI API', m.internal_url]] : []),
    ['Context', m.context ? m.context.toLocaleString() + ' tokens' : 'Auto'],
    ['Active requests', m.requests], ['Sleep mode', m.sleep_supported ? 'Available' : 'Unavailable']
  ];
  popup(m.title, `<dl>${info.map(([key,val]) => `<div><dt>${key}</dt>
    <dd>${esc(val ?? '—')}${['API endpoint','Open WebUI API','Model ID'].includes(key) && val ?
    `<button class="icon" type="button" aria-label="Copy ${key}" data-click="copy" data-copy="${esc(val)}">${icon('copy',15)}</button>` : ''}</dd></div>`).join('')}</dl>
    <details class="pi-config"><summary>Pi models.json</summary>
      ${piPreview(pi)}
      <button type="button" class="secondary" data-click="copy-pi" data-copy="${esc(pi)}">${icon('copy',16)}Copy Pi JSON</button>
    </details>
    <p class="hint">The memory budget is set by vLLM’s GPU memory utilization flag. Actual usage varies.</p>
    ${m.unverified ? '<p class="warning">Verify the GB10 image and restore its approved pin. Switch still counts the running engine’s memory budget.</p>' :
      !canManage(m) && !m.ephemeral ? '<p class="hint">To edit or delete this model, use its original Docker or Compose configuration.</p>' : ''}
    ${m.ephemeral ? '<p class="warning">Auto-remove is enabled. Stop is disabled to keep the container.</p>' : ''}
    ${!m.unverified && !m.sleep_supported ? '<p class="hint">Use Stop to release memory. Sleep needs a private, sleep-enabled vLLM server.</p>' : ''}`);
}
function toggleMenu(button, m) {
  const node = button.closest('article');
  if (node.querySelector('.menu')) return closeMenus();
  closeMenus();
  button.setAttribute('aria-expanded', 'true');
  const menu = document.createElement('div');
  menu.className = 'menu';
  const disabled = !isStopped(m) || unverifiedPeer(m) || state.job || pending || offline ? 'disabled' : '';
  menu.innerHTML = `<button data-click="details">${icon('info',17)}Model details</button>
    ${m.default_title && !m.unverified ? `<button data-click="rename" ${state.job || pending || offline ? 'disabled' : ''}>${icon('edit',17)}Rename model</button>` : ''}
    ${canManage(m) && !m.fixed_profile ? `<button data-click="edit" ${disabled}>${icon('edit',17)}Edit model</button>` : ''}
    <button data-click="family">${icon('layers',17)}Model family</button>
    ${canSaveAdapter(m) ? `<button data-click="add-lora" ${state.job?'disabled':''}>${icon('plus',17)}Add LoRA adapter</button>` : ''}
    ${isServing(m) && webui() ? `<a href="${esc(chatURL(weight(m)))}" target="_blank" rel="noopener noreferrer">${icon('chat',17)}Open chat ${icon('external',14)}</a>` : ''}
    ${state.login && !state.restricted && m.profile === 'nemochonk' && m.managed && m.access === 'webui' && m.has_key && !m.lora_rank &&
      Object.keys(availableVariants(m)).length && !unverifiedPeer(m) ?
      `<button data-click="variant" ${state.job || pending || offline ? 'disabled':''}>${icon('plus',17)}Add GB10 variant</button>` : ''}
    ${isServing(m) && m.internal_url && m.listed && m.has_key && state.registration?.connected &&
      state.reasoning_repos?.includes(m.repo.toLowerCase()) ?
      `<button data-click="reasoning" ${state.job || pending || offline ? 'disabled':''}>${icon('settings',17)}Reasoning presets</button>` : ''}
    ${isServing(m) && m.internal_url && state.registration?.connected ? `<button data-click="register" ${state.job?'disabled':''}>${icon('plus',17)}Register in Open WebUI</button>` : ''}
    <button data-click="copy" data-copy="${esc(weight(m))}">${icon('copy',17)}Copy model ID</button>
    <button data-click="copy-pi" data-copy="${esc(piModelJSON(m))}">${icon('code',17)}Copy Pi JSON</button>
    ${isServing(m) && m.sleep_supported ? `<button data-click="sleep" ${state.job?'disabled':''}>${icon('moon',17)}Sleep</button>` : ''}
    ${canManage(m) ? `<button data-click="delete" ${disabled}>${icon('trash',17)}Delete model</button>
      ${!isStopped(m) ? '<span class="menu-note">Stop this model to edit or delete it.</span>' : ''}` : ''}`;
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

// The browser may offer installation after Settings is already open.
let installEvent;
function setInstallEvent(event) {
  installEvent = event;
  const row = $('#install-app');
  if (row) row.hidden = !event;
}
window.addEventListener('beforeinstallprompt', event => {
  if (!matchMedia('(display-mode: browser)').matches) return;
  event.preventDefault();
  setInstallEvent(event);
});
window.addEventListener('appinstalled', () => setInstallEvent(null));

function settings() {
  const link = state?.registration;
  const showShareHint = navigator.standalone === false;
  popup('Settings', `${link ? `<div class="integration">
    <div><strong>Open WebUI registration</strong>
      <span class="hint">${link.connected ? 'Connected to ' + esc(link.target) : 'Automatically add new models'}</span>
    </div>
    <button class="subtle" data-click="connect" type="button">${link.connected ? 'Manage' : 'Connect'}</button>
  </div>` : ''}
    ${Object.keys(state?.services || {}).length ? `<details class="pi-config"><summary>Shared services</summary><dl>
      ${Object.entries(state.services).map(([name, status]) => `<div><dt>${esc(name)}</dt><dd>${esc(status)}</dd></div>`).join('')}
      </dl><p class="hint">Compose manages these services. Status reflects the last refresh.</p></details>` : ''}
    ${state?.restore_selected ? '<p class="hint">Docker restores the last model started here after reboot, unless you stopped it.</p>' : ''}
    ${state?.budget_limit ? `<p class="hint">Combined model memory budget limit on this host · ${esc(state.budget_limit)}%</p>` : ''}
    <label class="field">Open WebUI URL
    <input type="url" name="url" placeholder="${esc(state?.webui || 'http://localhost:3000')}" value="${esc(storage.read('webui'))}">
    <span class="hint">For chat links only. Leave blank to use the detected URL.</span></label>
    ${state?.compose_file ? `<label class="field">Trusted Compose file
      <input readonly value="${esc(state.compose_file)}">
      <span class="hint">Set on the host with VLLM_COMPOSE_FILE. Add model creates standalone containers and leaves this file unchanged.</span></label>` : ''}
    <label class="field">Refresh status<select name="interval">
      ${[5, 10, 30, 0].map(n => `<option value="${n}" ${n === Number(storage.read('interval') ?? 5) ? 'selected':''}>${n ? 'Every '+n+' seconds' : 'Manually'}</option>`).join('')}
    </select></label>
    <p class="hint">These preferences and your weight selection are saved in this browser.</p>${actions('Save changes')}
    <div id="install-app" class="integration" ${installEvent || showShareHint ? '' : 'hidden'}>
      <img src="/icon-192.png" width="40" height="40" alt="">
      <div><strong>vLLM Switch</strong>
        <span class="hint">${showShareHint
          ? 'In Safari, tap Share → Add to Home Screen.' : 'Open in its own window.'}</span>
      </div>
      ${showShareHint ? '' : '<button type="button" class="subtle" data-click="install" aria-label="Install vLLM Switch">Install</button>'}
    </div>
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
      form.dispatchEvent(new Event('adapterschange'));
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

function apiFields(model) {
  const automatic = state.registration?.connected;
  const selected = model?.access || (state.network && automatic ? 'webui' : 'local');
  return `<section class="api-access">
    <label class="field">API access<select name="access">
      ${Object.entries(accessLabels).map(([mode, label]) => {
        const unavailable = (mode === 'lan' && !state.lan_ip) || (mode === 'webui' && !state.network);
        return `<option value="${mode}" ${selected === mode ? 'selected' : ''} ${unavailable ? 'disabled' : ''}>${label}${unavailable ? ' (unavailable)' : ''}</option>`;
      }).join('')}
    </select></label>
    <p class="endpoint-preview" aria-live="polite"></p>
    <p class="hint warning lan-note" hidden>Use only on a trusted LAN. Traffic uses HTTP and some vLLM routes do not require a key.</p>
    <label class="choice" hidden><input type="checkbox" name="network" value="${esc(state.network)}">
      <span>Also join the Open WebUI network<small>${esc(state.network)}</small></span></label>
    <p class="hint connection-note" hidden></p>
    <div id="key-field" hidden>
      <div class="key-row">
        <label class="field">vLLM API key
          <input type="password" name="apiKey" autocomplete="new-password" minlength="16" maxlength="256" pattern="[!-~]{16,256}"
            title="Use 16–256 printable ASCII characters without spaces." disabled>
        </label>
        <button class="secondary generate-key" type="button">Generate</button>
        <button class="icon copy-key" type="button" aria-label="Copy new key" title="Copy new key" disabled>${icon('copy',17)}</button>
      </div>
      <p class="hint key-note" role="status"></p>
    </div>
    ${!state.lan_ip ? '<p class="hint">Start Switch in LAN mode to publish a LAN endpoint.</p>' : ''}
    ${!state.network ? '<p class="hint">Open WebUI needs a running container on a shared Docker network.</p>' : ''}
  </section>`;
}

function setupAccess(form, model) {
  const {access, network, apiKey, port} = form.elements;
  if (!access) return () => false;
  const lan = state.lan_ip;
  const automatic = state.registration?.connected;
  const panel = form.querySelector('.api-access');
  const note = panel.querySelector('.key-note');
  const copy = panel.querySelector('.copy-key');
  let alsoJoin = !!model?.api_network;
  network.oninput = () => alsoJoin = network.checked;
  panel.querySelector('.generate-key').onclick = () => {
    apiKey.value = 'sk-' + Array.from(crypto.getRandomValues(new Uint8Array(24)),
      byte => byte.toString(16).padStart(2, '0')).join('');
    apiKey.dispatchEvent(new Event('input', {bubbles:true}));
    copy.focus();
  };
  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(apiKey.value);
      note.textContent = 'Key copied. Save it before closing this dialog.';
    } catch {
      apiKey.type = 'text';
      apiKey.select();
      note.textContent = 'Copy the selected key manually.';
      apiKey.onblur = () => apiKey.type = 'password';
    }
  };
  return () => {
    const local = access.value === 'local';
    const onLan = access.value === 'lan';
    const share = access.value === 'webui' || (onLan && alsoJoin);
    const address = onLan ? lan : '127.0.0.1';
    const unavailable = !address || (share && !network.value);
    access.setCustomValidity(unavailable ? 'Select an available access mode.' : '');
    network.closest('label').hidden = !onLan || (!network.value && !model?.api_network);
    network.checked = share;
    network.disabled = !share && !onLan;
    panel.querySelector('.lan-note').hidden = !onLan;
    const name = model?.name || form.elements.namedItem('name')?.value || 'container';
    const hostURL = `http://${address}:${port.value || 'port'}/v1`;
    const internalURL = `http://${name}:8000/v1`;
    panel.querySelector('.endpoint-preview').textContent = unavailable ? 'Access mode unavailable' :
      (access.value === 'webui' ? internalURL : hostURL);
    const connection = panel.querySelector('.connection-note');
    connection.hidden = false;
    if (share && !network.value) {
      connection.textContent = 'Restore the Open WebUI network or choose access without it.';
    } else if (share) {
      connection.textContent = (onLan ? `Open WebUI uses ${internalURL}. ` : `Host access stays at ${hostURL}. `) +
        (automatic ? 'Switch registers this model on start.' : 'Add the internal URL and key to Open WebUI manually.');
    } else if (model?.api_network || (local && model?.has_key)) {
      connection.textContent = (local ? 'This removes the model’s API key. ' : '') +
        (model.api_network ? 'The model will leave the Open WebUI network. Existing providers stay configured.' : '');
    } else connection.hidden = true;
    panel.querySelector('#key-field').hidden = apiKey.disabled = local;
    if (local) apiKey.value = '';
    apiKey.required = !local && !model?.has_key && (onLan || !automatic);
    apiKey.placeholder = model?.has_key ? 'Keep current key' :
      apiKey.required ? 'At least 16 characters' : 'Generate on save';
    copy.disabled = !apiKey.value;
    note.textContent = apiKey.value ? 'Copy the new key before saving. Switch won’t show it again.' +
      (share && model?.has_key ? ' Update the key in any existing Open WebUI connection.' : '') :
      model?.has_key ? 'Leave blank to keep the current key.' :
      apiKey.required ? 'Enter or generate a key for API clients.' : 'Leave blank to generate a private key for Open WebUI.';
    return model && (access.value !== model.access || !!model.api_network !== share ||
      (share && network.value !== model.api_network) || !!apiKey.value || address !== model.endpoint?.[0]);
  };
}

const launchProfile = `<label class="field">Launch profile<select name="profile">
  <option value="standard">Standard · Safetensors</option>
</select></label>
<p class="hint profile-note" hidden>Requires a vLLM build with Mistral 5 support. Includes tool calling, reasoning and MTP. Start this model alone the first time. The weights take about 63 GB.</p>
<div class="pair gb10-tuning" hidden>
  <label class="field">MTP draft tokens<select name="draftTokens" disabled>
    <option>1</option><option>2</option><option>3</option>
  </select></label>
  <label class="field">Batch token limit<select name="batchTokens" disabled>
    <option value="4096">4,096</option><option value="8192">8,192</option>
  </select></label>
</div>`;

const parserFields = `<div class="parser-fields" hidden>
  <div class="pair" hidden>
    <label class="field">Tool parser<select name="toolParser" required disabled></select></label>
    <label class="field">Reasoning parser<select name="reasoningParser" disabled></select></label>
  </div>
  <p class="hint" role="status"></p>
  <details hidden><summary>Tool calling flags</summary><pre></pre></details>
</div>`;

function setupParsers(form, model) {
  const {image, profile, toolParser, reasoningParser} = form.elements;
  const panel = form.querySelector('.parser-fields');
  const status = panel.querySelector('[role=status]');
  const details = panel.querySelector('details');
  let tag, inventory;
  const populate = (select, names, empty, saved) => {
    const value = select.options.length ? select.value : saved;
    select.replaceChildren(new Option(empty, ''), ...names.map(name => new Option(name, name)));
    if (names.includes(value)) select.value = value;
  };
  const update = () => {
    const manual = profile.value === 'tools';
    const preset = state.tool_profiles[profile.value];
    image.setCustomValidity('');
    panel.hidden = !manual && !preset;
    panel.querySelector('.pair').hidden = !manual;
    toolParser.disabled = reasoningParser.disabled = !manual;
    if (panel.hidden) return;
    if (tag !== image.value) {
      tag = image.value;
      inventory = undefined;
      const selected = tag;
      request('images/parsers', {image:tag}).catch(() => null).then(result => {
        if (tag !== selected || !form.isConnected) return;
        inventory = result;
        populate(toolParser, result?.tools || [], 'Select parser', model?.tool_parser);
        populate(reasoningParser, result?.reasoning || [], 'Off', model?.reasoning_parser);
        update();
        form.dispatchEvent(new Event('input'));
      });
    }
    const flags = manual ? ['--enable-auto-tool-choice', '--tool-call-parser', toolParser.value,
      ...(reasoningParser.value ? ['--reasoning-parser', reasoningParser.value] : [])] : preset.flags;
    details.hidden = manual && !(inventory && toolParser.value);
    panel.querySelector('pre').textContent = flags.join(' ').replaceAll(' --', '\n--');
    let message, error = '';
    if (inventory === undefined) {
      message = 'Checking the local image…';
      if (manual) error = message;
    } else if (!inventory) {
      message = manual ? 'Could not list parsers. Choose another image or a built-in profile.' :
        'Could not verify this image. Check that it supports the flags below before saving.';
      if (manual) error = message;
    } else {
      const missing = [];
      for (const [flag, names, title] of [['--tool-call-parser', inventory.tools, 'tool parser'],
        ['--reasoning-parser', inventory.reasoning, 'reasoning parser']]) {
        const index = flags.indexOf(flag);
        if (index >= 0 && flags[index+1] && !names.includes(flags[index+1])) missing.push(flags[index+1] + ' ' + title);
      }
      if (flags.includes('--chat-template') && !inventory.gemma4_template) missing.push('Gemma 4 chat template');
      if (missing.length) error = 'Missing ' + missing.join(' and ') + '. Change the image or launch profile.';
      message = error || (manual ? 'Choose parsers that match the model’s chat template.' :
        'Automatic tool calling enabled. Required parsers' + (flags.includes('--chat-template') ? ' and template' : '') + ' found.');
    }
    status.textContent = message;
    status.classList.toggle('warning', !!error || inventory === null);
    image.setCustomValidity(error);
  };
  toolParser.oninput = reasoningParser.oninput = update;
  return update;
}

function setupProfile(form, nemoRepo, model, gb10) {
  const {profile, repo, budget, context, image} = form.elements;
  const name = form.elements.namedItem('name');
  const note = form.querySelector('.profile-note');
  const tuning = form.querySelector('.gb10-tuning');
  form.elements.draftTokens.value = String(model?.draft_tokens ?? 3);
  form.elements.batchTokens.value = String(model?.batch_tokens ?? 8192);
  const stockHelp = note.textContent;
  const hasVariant = model && state.models.some(peer => peer.variant_of === model.name);
  const variants = gb10 && !model?.lora_rank && !hasVariant ? state.profiles || {} : {};
  const presets = state.tool_profiles;
  for (const [key, preset] of Object.entries(presets)) profile.add(new Option(preset.title, key));
  profile.add(new Option('Tool calling · choose parsers', 'tools'));
  for (const [value, title] of Object.entries(variants)) profile.add(new Option(title, value));
  const stockImages = [...image.options].filter(o => o.value !== gb10);
  const stock = stockImages.find(o => o.value !== presets.muse_glimmer?.image) || stockImages[0];
  let stockImage = model?.image !== gb10 && model?.image || stock?.value;
  if (!model && stock) image.value = stock.value;
  let customName = false;
  const editedLimits = new Set();
  for (const field of [budget, context]) field.addEventListener('input', () => editedLimits.add(field));
  if (name) name.oninput = () => customName = true;
  profile.value = model?.profile || (stock ? 'standard' : Object.keys(variants)[0]);
  const matches = id => repo.value.trim().toLowerCase() === id.toLowerCase();
  const suggested = () => Object.keys(presets).find(key => presets[key].repos.some(matches));
  const isNemo = () => profile.value.startsWith('nemochonk');
  const optimized = () => Object.hasOwn(variants, profile.value);
  const updateParsers = setupParsers(form, model);
  const update = () => {
    const nemo = isNemo(), fast = optimized();
    const muse = profile.value === 'muse_glimmer';
    const match = suggested();
    context.required = !muse;
    context.placeholder = muse ? 'Auto' : '';
    note.hidden = !nemo && !muse && profile.value !== 'standard';
    form.querySelector('.cache-only').hidden = fast;
    tuning.hidden = !fast;
    for (const select of tuning.querySelectorAll('select')) select.disabled = !fast;
    note.textContent = muse ? 'Use ' + presets.muse_glimmer.image + ' or a compatible build. DFlash uses the NVFP4 assistant with 15 draft tokens. Leave context blank for automatic sizing.' :
      fast ? 'Uses the pinned local image and read-only NemoChonk checkpoint. Quantizes at startup. No extra weights download. Run alone first.' :
      nemo ? stockHelp : match ? 'Tool calling is off. Select ' + presets[match].title + ' to enable it.' :
      repo.value.includes('/') ? 'No matching profile. For automatic tool calling, choose parsers under Launch profile.' :
      'Enter a model ID to match a profile, or choose parsers for automatic tool calling.';
    for (const option of image.options) option.disabled = (option.value === gb10) !== fast;
    if (fast) image.value = gb10;
    else if (image.value === gb10 && stockImage) image.value = stockImage;
    updateParsers();
    if (name && !customName) {
      const base = repo.value.trim().split('/').pop().toLowerCase().replace(/[^a-z0-9]+/g,'-');
      name.value = fast ? 'vllm-' + profile.value : nemo ? 'vllm-nemochonk-nano-95b-a7b' : base ? ('vllm-' + base).slice(0,63) : '';
    }
    const add = form.querySelector('#add-adapter');
    if (add) {
      add.hidden = fast || form.querySelectorAll('.adapter-editor').length >= 8;
      form.querySelector('.adapter-note').hidden = fast;
      profile.setCustomValidity(fast && form.querySelector('#adapters .repo-check') ? 'Remove startup adapters before selecting GB10.' : '');
    }
  };
  form.addEventListener('adapterschange', update);
  function applyProfile() {
    const e2b = profile.value === 'gemma4' && matches(presets.gemma4.repos[0]);
    const muse = profile.value === 'muse_glimmer';
    const preferred = presets[profile.value]?.image;
    if (preferred && stockImages.some(o => o.value === preferred)) image.value = preferred;
    else if (!optimized() && stockImage) image.value = stockImage;
    const saved = [budget.defaultValue, context.defaultValue || (muse ? '' : 32768)];
    const [memory, tokens] = model && matches(model.repo) ? saved :
      muse ? [70, ''] : isNemo() ? [65, 262144] : profile.value === 'qwen35' ? [15, 131072] :
      e2b ? [15, 128000] : saved;
    if (!editedLimits.has(budget)) budget.value = memory;
    if (!editedLimits.has(context)) context.value = tokens;
    update();
  }
  for (const option of profile.options) {
    option.disabled = (model?.variant_of && !Object.hasOwn(variants, option.value)) ||
      (hasVariant && option.value !== 'nemochonk') || (!stock && !Object.hasOwn(variants, option.value)) ||
      (repo.readOnly && !['standard', 'tools'].includes(option.value) &&
        (Object.hasOwn(variants, option.value) ? !matches(nemoRepo) : option.value !== suggested()));
  }
  image.oninput = () => {
    if (!optimized()) stockImage = image.value;
    updateParsers();
  };
  profile.oninput = () => {
    const preset = presets[isNemo() ? 'nemochonk' : profile.value];
    if (preset && !preset.repos.some(matches)) {
      repo.value = preset.repos[0];
      repo.dispatchEvent(new Event('input', {bubbles:true}));
    }
    applyProfile();
  };
  repo.oninput = () => {
    const next = profile.value === 'tools' || (optimized() && matches(nemoRepo)) ?
      profile.value : suggested() || 'standard';
    if (profile.value !== next || next === 'gemma4') {
      profile.value = next;
      applyProfile();
    } else update();
  };
  if (!stock && !model && optimized()) {
    repo.value = nemoRepo;
    repo.readOnly = true;
    applyProfile();
  } else update();
}

function modelSettings(images, port, model) {
  const compose = !!model?.compose_service;
  const percentage = model ? Math.round(model.budget * 100) || '' : 30;
  return `${compose ? '' : `<label class="field">Local image<select name="image">
      ${images.map(i => `<option ${i === model?.image ? 'selected' : ''}>${esc(i)}</option>`).join('')}
    </select></label>${parserFields}`}
    <div class="pair">
      <label class="field">Memory budget (%)<input type="number" name="budget" value="${percentage}" min="1" max="100" required></label>
      ${compose ? '' : `<label class="field">Host port<input type="number" name="port" value="${port}" min="1024" max="65535" required></label>`}
    </div>
    <p class="hint budget-hint" aria-live="polite"><strong></strong> for weights, runtime and KV cache.</p>
    <label class="field">Context window (tokens)<input type="number" name="context" value="${model ? model.context ?? '' : 32768}" min="128" max="2097152" required></label>
    ${compose ? '' : `<label class="choice cache-only"><input type="checkbox" name="offline" ${model?.offline ? 'checked' : ''}>
      <span>Use cached Hugging Face files only<small>Startup fails if a required model or adapter file is missing.</small></span></label>`}
    ${compose ? '' : apiFields(model)}`;
}

function trackSettings(form, model, nemoRepo, gb10) {
  const {budget:input, port} = form.elements;
  if (form.elements.profile) setupProfile(form, nemoRepo, model, gb10);
  const hint = form.querySelector('.budget-hint strong');
  const shared = model && (model.variant_of || state.models.some(peer => peer.variant_of === model.name));
  if (shared) {
    port.readOnly = true;
    form.elements.repo.readOnly = true;
    form.querySelector('.api-access').outerHTML = '<p class="hint">The model ID, private API port and credentials are shared with the other variant.</p>';
  }
  const updateAccess = setupAccess(form, model);
  const update = () => {
    const accessChanged = updateAccess();
    const amount = input.validity.valid && budget({budget:input.valueAsNumber / 100});
    hint.textContent = amount ? size(amount) : 'Budget';
    if (port && !shared) {
      const taken = state.models.some(m => m.id !== model?.id && m.endpoint?.[1] === port.valueAsNumber);
      port.setCustomValidity(taken ? 'This port belongs to another model.' : '');
    }
    if (model) {
      const {image, repo, context, profile} = form.elements;
      const {draftTokens, batchTokens} = form.elements;
      const {toolParser, reasoningParser} = form.elements;
      form.querySelector('[type=submit]').disabled = !accessChanged &&
        (!toolParser || toolParser.disabled || (toolParser.value === model.tool_parser &&
          reasoningParser.value === model.reasoning_parser)) &&
        (!draftTokens || draftTokens.disabled || (Number(draftTokens.value) === (model.draft_tokens ?? 3) &&
          Number(batchTokens.value) === (model.batch_tokens ?? 8192))) &&
        (!form.elements.offline || form.elements.offline.checked === !!model.offline) &&
        input.valueAsNumber === Math.round(model.budget * 100) && (context.value ? context.valueAsNumber : null) === model.context &&
        (!port || port.valueAsNumber === model.endpoint?.[1]) &&
        (!profile || profile.value === (model.profile || 'standard')) &&
        (!image || image.value === model.image) && (!repo || repo.value.trim() === model.repo);
    }
  };
  form.addEventListener('input', update);
  update();
}

function readSettings(form) {
  const data = Object.fromEntries(form);
  if (data.profile) data.offline = form.has('offline') || data.profile.startsWith('nemochonk-');
  for (const k of ['port','budget','draftTokens','batchTokens']) if (k in data) data[k] = Number(data[k]);
  data.context = data.profile === 'muse_glimmer' && data.context === '' ? 'auto' : Number(data.context);
  if (data.repo) data.repo = data.repo.trim();
  return data;
}

async function editModel(m) {
  const compose = !!m.compose_service;
  let images = [], nemochonk, gb10;
  if (!compose) {
    popup('Edit model', '<p>Looking for local vLLM images…</p>');
    const loading = modal.querySelector('form');
    ({images, nemochonk, gb10} = await request('images'));
    if (!modal.open || !modal.contains(loading)) return;
    if (!images.includes(m.image)) images.unshift(m.image);
  }
  popup('Edit model', `<p><strong>${esc(m.name)}</strong>${compose ? ` · ${esc(m.repo)}` : ''}</p>
    ${compose ? '' : `${launchProfile}<label class="field">Hugging Face model ID
      <input name="repo" required maxlength="193" value="${esc(m.repo)}" autocomplete="off" ${m.lora_rank ? 'readonly' : ''}>
      ${m.lora_rank ? '<span class="hint">Startup adapters require the original base model.</span>' : ''}</label>`}
    ${modelSettings(images, m.endpoint?.[1] ?? '', m)}
    <p class="hint model-note">${compose ? `Switch updates service <strong>${esc(m.compose_service)}</strong> in Compose.` :
      'Switch keeps the served ID and startup adapters.'}
      Saving replaces the stopped container. Cached weights stay on disk. Files saved only inside the container are lost.</p>
    <p class="warning" role="alert"></p>
    ${actions(compose ? 'Review changes' : 'Save changes')}`, async fields => {
    const data = {action:compose ? 'edit_compose' : 'edit', id:m.id, ...readSettings(fields)};
    if (!compose) return submit(data);
    const button = form.querySelector('[type=submit]');
    button.disabled = true;
    button.textContent = 'Checking…';
    try {
      const confirmation = await request('models/preview', data);
      if (!modal.open || !modal.contains(form)) return;
      popup('Save Compose changes?', `<p>Back up the Compose file and recreate <strong>${esc(m.name)}</strong>. It will stay stopped.</p>
        <dl><div><dt>Memory budget</dt><dd>${m.budget ? percent(m.budget) : 'Default'} → ${data.budget}%</dd></div>
        <div><dt>Context window</dt><dd>${m.context?.toLocaleString() || 'Auto'} → ${data.context.toLocaleString()}</dd></div></dl>
        ${confirmation.keepEnvironment ? '<p class="hint">Pending environment edits will stay in Compose. The container will keep its current settings.</p>' : ''}
        ${actions('Save changes')}`, () => submit({...data, confirmation}));
    } catch (e) {
      form.querySelector('[role=alert]').textContent = e.message;
      button.disabled = false;
      button.textContent = 'Review changes';
    }
  });
  const form = modal.querySelector('form');
  trackSettings(form, m, nemochonk, gb10);
  form.elements.budget.focus();
}

async function deleteModel(m) {
  const data = {action:m.compose_service ? 'delete_compose' : 'delete', id:m.id};
  popup('Delete model', '<p>Checking cached weights and other models that use them…</p>');
  const loading = modal.querySelector('form');
  data.confirmation = await request('models/preview', data);
  if (!modal.open || !modal.contains(loading)) return;
  const {cache, repo, name} = data.confirmation;
  if (name !== m.name || repo !== m.repo) throw new Error('Model changed. Refresh and retry.');
  const estimate = cache.bytes < 1024 ** 3
    ? Math.ceil(cache.bytes / 1024 ** 2) + ' MiB' : size(cache.bytes / 1024 ** 3);
  const contents = cache.revisions === 0 ? 'the unfinished download' :
    cache.revisions === 1 ? 'the cached weights' : `all ${esc(cache.revisions)} cached revisions`;
  const kept = {
    shared:'Another container or service uses these weights. Switch will keep them.',
    variant:'Switch will keep the base model and its shared weights.',
    absent:'No cached weights were found for this model.',
    unsupported:'Switch cannot safely clean up this storage. Any mounted weights will stay on disk.'
  };
  popup('Delete model?', `<p><strong>${esc(m.repo)}</strong></p>
    <div class="delete-warning">
      ${cache.state === 'remove' ? `<p class="delete-size">Estimated space freed <strong>${esc(estimate)}</strong></p>` : ''}
      <p><strong>This cannot be undone.</strong> Switch will delete the container${cache.state === 'remove' ? ', its local files and ' + contents : ' and files stored only inside it'}.</p>
      ${m.compose_service ? `<p>Switch will back up the Compose file and remove service <strong>${esc(m.compose_service)}</strong>.</p>` : ''}
      ${cache.state === 'remove' ? '<p>Archive the model first if you need a copy.</p>' : ''}
    </div>
    ${cache.state !== 'remove' ? `<p class="warning">${esc(kept[cache.state])}</p>` : ''}
    <p>Shared files, local adapters, Docker images and Open WebUI connections stay in place.</p>
    <label class="field">Type <strong>${esc(m.name)}</strong> to confirm
      <input name="confirmName" required autocomplete="off" autocapitalize="off" spellcheck="false">
    </label>
    ${actions('Delete model','danger')}`, fields => {
    const confirmName = fields.get('confirmName');
    if (confirmName === m.name) submit({...data, confirmName});
  });
  const input = modal.querySelector('[name=confirmName]');
  const button = modal.querySelector('[type=submit]');
  button.disabled = true;
  input.oninput = () => button.disabled = input.value !== m.name;
  input.focus();
}

async function add() {
  popup('Add model', '<p>Looking for local vLLM images…</p>');
  const {images, nemochonk, gb10} = await request('images');
  if (!modal.open || $('#modal-title').textContent !== 'Add model') return;
  if (!images.length) return popup('Add model', '<p>No local vllm/vllm-openai images found. Install a tagged image in Docker to create a container.</p>');
  let port = 8000;
  while (state.models.some(m => m.endpoint?.[1] === port)) port++;
  popup('Add model', `<p>Create a stopped vLLM container. Stock profiles fetch any missing weights on first start.</p>
    ${launchProfile}
    <label class="field">Hugging Face model ID<input name="repo" required maxlength="193" placeholder="owner/model" autocomplete="off"></label>
    <label class="field">Display name
      <input name="displayName" maxlength="96" autocomplete="off" placeholder="Automatic">
      <span class="hint">Optional. Switch uses this name when adding a new model to Open WebUI.</span></label>
    <label class="field">Container name<input name="name" required maxlength="63" pattern="[a-z0-9][a-z0-9_\\-]*" placeholder="vllm-model"></label>
    ${modelSettings(images, port)}
    ${adapterFields}
    <button type="button" class="secondary" id="add-adapter">${icon('plus',16)}Add LoRA adapter</button>
    <p class="hint adapter-note">These adapters load at every start and can increase memory use. Only use sources you trust.</p>
    ${state.registration && !state.registration.connected ? '<p class="hint">Connect Open WebUI in Settings to register new models automatically.</p>' : ''}
    <p class="hint">For public safetensors models. Existing Docker containers are detected automatically.</p>
    ${actions('Add model')}`, form => {
    submit({action:'create', ...readSettings(form), adapters:readAdapters()});
  });
  trackSettings(modal.querySelector('form'), null, nemochonk, gb10);
  const inputs = modal.querySelector('form').elements;
  const readAdapters = adapterPicker(modal.querySelector('form'));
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
      case 'install': {
        const event = installEvent;
        setInstallEvent(null);
        await event.prompt();
        break;
      }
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
      case 'variants': variants(m); break;
      case 'family': editFamily(m); break;
      case 'variant':
        popup('Add GB10 variant', `<p>Create a stopped engine for <strong>${esc(m.title)}</strong>. All variants share the model ID, cached checkpoint, private API port and Open WebUI key. Only one can run at a time.</p>
          <label class="field">Launch profile<select name="profile">${Object.entries(availableVariants(m)).map(([v,t]) => `<option value="${esc(v)}">${esc(t)}</option>`).join('')}</select></label>
          ${Object.keys(state.tuned_profiles || {}).length ? '<p class="hint">Fast and BF16 head use fixed settings with a 75% memory budget, 304,640 tokens and up to ten chats.</p>' : ''}
          ${actions('Add variant')}`, fields => submit({action:'variant',id:m.id,profile:fields.get('profile')}));
        break;
      case 'reasoning': await reasoningPresets(m); break;
      case 'rename': renameModel(m); break;
      case 'edit': await editModel(m); break;
      case 'delete': await deleteModel(m); break;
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
      case 'copy-pi': await copyPi(btn); break;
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
  for (const field of modal.querySelectorAll('input[type=password], [name=apiKey]')) field.value = '';
});
document.addEventListener('visibilitychange', () => document.hidden ? clearTimeout(poll) : refresh());
small.addEventListener('change', () => state && showHardware(state.gpu));
refresh();
