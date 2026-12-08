// Validate a Groq response against the input transcript before any delivery.
const meeting = $('Prepare extraction').first().json.meeting;
const cues = new Map(meeting.cues.map(cue => [cue.id, cue]));
if (cues.size !== meeting.cues.length) throw new Error('Duplicate cue IDs');
const response = JSON.parse($input.first().json.choices[0].message.content);
if (!response || !Array.isArray(response.actions) || !Array.isArray(response.decisions)) {
  throw new Error('Expected action and decision arrays');
}
const seen = new Set();
function validate(item, kind) {
  if (!item || Array.isArray(item) || typeof item !== 'object' ||
      typeof item.cue_id !== 'string' || !cues.has(item.cue_id)) {
    throw new Error('Invalid or unknown evidence cue');
  }
  const field = kind === 'actions' ? 'description' : 'text';
  if (typeof item[field] !== 'string' || !item[field].trim()) throw new Error('Missing extraction text');
  const cue = cues.get(item.cue_id);
  let clean;
  if (kind === 'actions') {
    if (typeof item.id !== 'string' || !item.id || seen.has(item.id)) throw new Error('Missing or duplicate action ID');
    if (item.supersedes != null && (typeof item.supersedes !== 'string' || !seen.has(item.supersedes))) {
      throw new Error('Correction must reference an earlier action');
    }
    seen.add(item.id);
    for (const key of ['owner_wording', 'deadline_wording']) {
      if (!Object.hasOwn(item, key) || (item[key] !== null && typeof item[key] !== 'string')) {
        throw new Error('Missing or invalid original wording');
      }
    }
    clean = {id: item.id, description: item.description, cue_id: item.cue_id,
             owner_wording: item.owner_wording, deadline_wording: item.deadline_wording};
    if (item.supersedes != null) clean.supersedes = item.supersedes;
  } else {
    clean = {cue_id: item.cue_id, text: item.text};
  }
  return {...clean, quote: cue.text, start_ms: cue.start_ms};
}
return [{json: {...meeting, actions: response.actions.map(x => validate(x, 'actions')),
                decisions: response.decisions.map(x => validate(x, 'decisions'))}}];
