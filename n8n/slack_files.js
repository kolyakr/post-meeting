// One item per file of the claimed message; nothing when no recording was claimed.
const claim = $input.first().json.claim;
if (!claim) return [];
const {channel, recordings} = $('Find recordings').first().json;
const {files, started_at} = recordings.find(item => item.ts === claim.ts);
// The intake service receives the files as base64 in one request of at most 100 MB.
if (files.reduce((sum, file) => sum + file.size, 0) > 70000000) throw new Error('Recording is larger than 70 MB');
return files.map(file => ({json: {...file, channel, started_at, ts: claim.ts, attempt: claim.attempt}}));
