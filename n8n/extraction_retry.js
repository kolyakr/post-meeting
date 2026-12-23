const response = $input.first().json;
const prepared = $('Prepare extraction').first().json;
const {max_attempts: maxAttempts} = prepared;
const parts = prepared.parts ?? [prepared.meeting.cues];
// The previous loop item carries the progress of a transcript sent in several parts.
const previous = $runIndex > 0 ? $('Wait before retry').first(0, $runIndex - 1).json : {};
const progress = previous.progress ?? {part: 0, first_run: 0, attempts: 0, actions: [], decisions: []};
const request = previous.request ?? prepared.request;
const attempt = $runIndex + 1 - progress.first_run;

function failure(code) {
  return [{json: {status: 'failed', attempts: attempt, error_code: code}}];
}

// Wait until the token allowance refills, for example "42.5s" or "1m2.5s", but no longer than a minute.
function tokenWait() {
  const match = /^(?:(\d+)m)?(?:([\d.]+)s)?$/.exec(String(response.headers?.['x-ratelimit-reset-tokens'] ?? '').trim());
  const seconds = match ? Number(match[1] ?? 0) * 60 + Number(match[2] ?? 0) : 0;
  return Math.min(60, Math.max(1, Math.ceil(seconds)));
}

// The model may restart its numbering in a later part; keep action ids unique within the meeting.
function renameReusedIds(envelope, earlierActions) {
  const message = envelope.choices[0].message;
  const content = JSON.parse(message.content);
  const taken = new Set(earlierActions.map(action => action.id));
  const renamed = new Map();
  for (const action of content.actions) {
    if (renamed.has(action.supersedes)) action.supersedes = renamed.get(action.supersedes);
    if (!taken.has(action.id)) continue;
    const unique = `part${progress.part + 1}-${action.id}`;
    renamed.set(action.id, unique);
    action.id = unique;
  }
  message.content = JSON.stringify(content);
}

// One malformed reply should not discard a long meeting: ask for the same part again, within the attempt limit.
function unusable(code) {
  if (parts.length < 2 || attempt >= maxAttempts) return failure(code);
  return [{json: {status: 'retry', attempts: attempt, wait_seconds: tokenWait(), progress, request}}];
}

function partRequest(part, actions, decisions) {
  const {started_at, timezone, roster} = prepared.meeting;
  const earlier = {
    actions: actions.map(({id, description, owner_wording, deadline_wording, quote}) =>
      ({id, description, owner_wording, deadline_wording, quote})),
    decisions: decisions.map(({text}) => text),
  };
  const [system] = prepared.request.messages;
  const continuation = 'This is a later part of one meeting. The earlier field lists what previous parts already ' +
    'contained: do not return those actions or decisions again when a speaker only repeats or summarizes them. ' +
    'Use new action ids. Set supersedes to an earlier action id only for an explicit correction.';
  return {...prepared.request, messages: [{...system, content: system.content + '\n' + continuation},
    {role: 'user', content: JSON.stringify({started_at, timezone, roster, earlier, cues: parts[part]})}]};
}

if (response.statusCode === 429) {
  const limit = 30;
  const header = String(response.headers?.['retry-after'] ?? '').trim();
  const delay = /^\d+(\.\d+)?$/.test(header)
    ? Number(header)
    : (Date.parse(header) - Date.now()) / 1000;
  const wait = Math.max(1, Math.ceil(Number.isNaN(delay) ? 2 ** (attempt - 1) : delay));
  if (attempt >= maxAttempts || wait > limit) return failure('rate_limited');
  return [{json: {status: 'retry', attempts: attempt, wait_seconds: wait, progress, request}}];
}

if (!Number.isInteger(response.statusCode) || response.statusCode < 200 || response.statusCode >= 300) {
  const malformed = response.statusCode === 400 && String(response.body).includes('json_validate_failed');
  return malformed ? unusable('provider_error') : failure('provider_error');
}

try {
  const envelope = typeof response.body === 'string' ? JSON.parse(response.body) : response.body;
  if (progress.part > 0) renameReusedIds(envelope, progress.actions);
  const [{json: found}] = validateEvidence({first: () => ({json: envelope})}, $, progress.actions);
  const actions = [...progress.actions, ...found.actions];
  const decisions = [...progress.decisions, ...found.decisions];
  const attempts = Math.max(progress.attempts, attempt);
  const part = progress.part + 1;
  if (part >= parts.length) return [{json: {status: 'succeeded', attempts, result: {actions, decisions}}}];
  return [{json: {status: 'retry', attempts, wait_seconds: tokenWait(),
    progress: {part, first_run: $runIndex + 1, attempts, actions, decisions}, request: partRequest(part, actions, decisions)}}];
} catch {
  return unusable('invalid_output');
}
