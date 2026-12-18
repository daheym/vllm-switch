const form = document.querySelector('form');
const submit = form.querySelector('button');
const error = document.querySelector('[role=alert]');
const fields = form.elements;
const headers = {'X-Model-UI':'1'};
try {
  const response = await fetch('/api/session', {headers});
  if (!response.ok) throw new Error();
  const {setup, signedIn} = await response.json();
  if (signedIn) location.replace('/');
  if (setup) {
    document.title = 'Set up · vLLM Switch';
    document.querySelector('h1').textContent = 'Set your password';
    document.querySelector('#label').textContent = 'One-time setup code';
    fields.password.autocomplete = 'one-time-code';
    document.querySelector('#enroll').hidden = false;
    fields.new.disabled = fields.confirm.disabled = false;
    submit.textContent = 'Save and sign in';
  }
  form.hidden = false;
  fields.password.focus();
} catch {
  error.textContent = 'Unable to reach the dashboard. Reload to try again.';
}

form.onsubmit = async event => {
  event.preventDefault();
  error.textContent = '';
  if (fields.new.value !== fields.confirm.value) {
    error.textContent = 'The passwords do not match.';
    fields.confirm.focus();
    return;
  }
  submit.disabled = true;
  try {
    const response = await fetch('/api/login', {
      method:'POST', headers:{...headers,'Content-Type':'application/json'},
      body:JSON.stringify({password:fields.password.value, new:fields.new.value})
    });
    if (response.ok) {
      form.reset();
      location.replace('/');
    } else {
      error.textContent = (await response.json()).error;
      fields.password.select();
    }
  } catch {
    error.textContent = 'Unable to reach the dashboard. Try again.';
  } finally {
    submit.disabled = false;
  }
};
