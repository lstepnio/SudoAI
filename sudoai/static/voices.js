{
  const preview = document.querySelector('#live-preview');
  const transcript = document.querySelector('#live-transcript');
  const profiles = document.querySelector('#voice-profile-list');
  const form = document.querySelector('#voice-enrollment');
  let cursor = '';
  let refreshing = false;

  async function refresh() {
    if (!preview || refreshing) return;
    refreshing = true;
    try {
      const result = await api('/api/v1/sessions/' + preview.dataset.session + '/live', 'GET');
      const last = JSON.stringify(result.segments);
      if (cursor === last) return;
      cursor = last;
      const rows = result.segments.flatMap(chunk => {
        if (chunk.segments.length) {
          const aligned = chunk.segments.every(part => part.text_source === 'speech_transcription');
          const turns = chunk.segments.map(part => ({
            label: part.label,
            text: part.text,
            scope: (part.identity_status === 'unverified_match' ? 'voice match estimate' : 'within this clip')
              + (aligned ? '' : ', speaker-model wording')
          }));
          return aligned ? turns : [{label: 'Transcript', text: chunk.text, scope: 'audio source'}, ...turns];
        }
        return [{label: chunk.speaker.label, text: chunk.text, scope: 'audio source'}];
      });
      transcript.replaceChildren(...rows.map(row => {
        const text = document.createElement('p');
        text.textContent = row.label + ' (' + row.scope + ') · ' + row.text;
        return text;
      }));
      if (!rows.length) transcript.textContent = 'No live transcript yet.';
    } finally {
      refreshing = false;
    }
  }

  async function refreshProfiles() {
    const saved = await api('/api/v1/voice-profiles', 'GET');
    profiles.replaceChildren(...saved.map(profile => {
      const row = document.createElement('p');
      row.append(profile.name + (profile.available ? ' ' : ' (expired) '));
      const revoke = document.createElement('button');
      revoke.type = 'button';
      revoke.textContent = 'Remove';
      revoke.addEventListener('click', async () => {
        try {
          await api('/api/v1/voice-profiles/' + profile.id, 'DELETE');
          await refreshProfiles();
        } catch (err) { notice.textContent = err.message; }
      });
      row.append(revoke);
      return row;
    }));
  }

  bind('#refresh-live', 'click', refresh);
  if (preview?.dataset.active === 'True') {
    refresh().catch(() => {});
    setInterval(() => { if (!document.hidden) refresh().catch(() => {}); }, 5000);
  }
  if (profiles) refreshProfiles().catch(err => { notice.textContent = err.message; });
  bind('#preview-voice-clip', 'click', () => {
    document.querySelector('#voice-clip').src = '/api/v1/sessions/' + form.dataset.session + '/audio/mic/' + form.elements.clip.value;
  });
  bind('#voice-enrollment', 'submit', async enrollment => {
    const fields = enrollment.elements;
    await api('/api/v1/voice-profiles', 'POST', {
      name: fields.profile_name.value,
      session_id: enrollment.dataset.session,
      track: 'mic',
      seq: Number(fields.clip.value),
      start_ms: Math.round(Number(fields.start.value) * 1000),
      end_ms: Math.round(Number(fields.end.value) * 1000),
      consent: fields.consent.checked
    });
    fields.consent.checked = false;
    notice.textContent = 'Voice profile saved.';
    await refreshProfiles();
  });
}
