// Build the chair's form from the stored item; transcript text is untrusted.
const item = $input.first().json.item;
if (!item || !item.roster || typeof item.roster !== 'object' || Array.isArray(item.roster)) {
  throw new Error('Review item has no roster');
}
const escape = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]));
const timestamp = milliseconds => {
  const seconds = Math.floor(milliseconds / 1000);
  return [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
    .map(n => String(n).padStart(2, '0')).join(':');
};
const owner_by_label = {'Unassigned': ''};
for (const [id, entry] of Object.entries(item.roster)) {
  const name = typeof entry === 'string' ? entry : entry && entry.name;
  if (typeof name !== 'string' || !name) throw new Error('Invalid roster entry');
  owner_by_label[`${name} [${id}]`] = id;
}
const evidence = Array.isArray(item.supporting_evidence) && item.supporting_evidence.length
  ? item.supporting_evidence : [{quote: item.quote, start_ms: item.start_ms}];
const html = evidence.map(cue => `<p><strong>Source (${escape(timestamp(cue.start_ms))}):</strong> ${escape(cue.quote)}</p>`).join('') +
             `<p><strong>Reason:</strong> ${escape(item.reason)}</p>`;
return [{json: {owner_by_label, fields: [
  {fieldType: 'html', html},
  {fieldName: 'description', fieldLabel: 'Action', fieldType: 'textarea', defaultValue: item.description, requiredField: true},
  {fieldName: 'owner', fieldLabel: 'Owner', fieldType: 'dropdown', fieldOptions: {values: Object.keys(owner_by_label).map(option => ({option}))}, requiredField: true},
  {fieldName: 'due', fieldLabel: 'Due date (optional)', fieldType: 'date', defaultValue: item.due_on || ''},
  {fieldName: 'decision', fieldLabel: 'Decision', fieldType: 'dropdown', fieldOptions: {values: [{option: 'Approve'}, {option: 'Dismiss'}]}, requiredField: true}
]}}];
