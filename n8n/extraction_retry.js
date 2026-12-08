const response = $input.first().json;
const attempt = $runIndex + 1;
const {max_attempts: maxAttempts} = $('Prepare extraction').first().json;

function failure(code) {
  return [{json: {status: 'failed', attempts: attempt, error_code: code}}];
}

if (response.statusCode === 429) {
  const limit = 30;
  const header = String(response.headers?.['retry-after'] ?? '').trim();
  const delay = /^\d+(\.\d+)?$/.test(header)
    ? Number(header)
    : (Date.parse(header) - Date.now()) / 1000;
  const wait = Math.max(1, Math.ceil(Number.isNaN(delay) ? 2 ** (attempt - 1) : delay));
  if (attempt >= maxAttempts || wait > limit) return failure('rate_limited');
  return [{json: {status: 'retry', attempts: attempt, wait_seconds: wait}}];
}

if (!Number.isInteger(response.statusCode) || response.statusCode < 200 || response.statusCode >= 300) {
  return failure('provider_error');
}

try {
  const envelope = typeof response.body === 'string' ? JSON.parse(response.body) : response.body;
  const [{json: {actions, decisions}}] = validateEvidence({first: () => ({json: envelope})}, $);
  return [{json: {status: 'succeeded', attempts: attempt, result: {actions, decisions}}}];
} catch {
  return failure('invalid_output');
}
