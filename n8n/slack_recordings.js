// Pick channel messages that carry a recording and decide who speaks in each file.
const reply = $input.first().json;
if (!reply.ok) throw new Error('Slack history: ' + (reply.error || 'unknown error'));
const config = $('Load delivery configuration').first().json.config;
const {roster, speakers = {}, timezone} = config.slack_intake ?? {};
if (!roster) throw new Error('slack_intake is not configured');
const normal = value => String(value).normalize('NFKC').toLowerCase().trim();

function speaker(message, file) {
  // A clip is recorded inside Slack by the person who posts it.
  if (['slack_video', 'slack_audio'].includes(file.subtype)) return speakers[message.user] ?? 'unknown';
  // An uploaded file may be a whole meeting, so it has one speaker only if it is named after one.
  const stem = normal(String(file.name ?? '').replace(/\.[^.]*$/, ''));
  return Object.keys(roster).find(id => normal(id) === stem || normal(roster[id]) === stem) ?? 'unknown';
}

// A recording is often posted later than the meeting. A date in the message, such as 21.12.2026 10:00, is the meeting's.
function meetingStart(message) {
  const found = /(?<!\d)(\d{1,2})\.(\d{1,2})\.(\d{4})(?!\d)(?:\D{1,4}(\d{1,2}):(\d{2}))?/.exec(message.text ?? '');
  if (!found) return null;
  const [day, month, year, hour = 12, minute = 0] = found.slice(1).map(part => part === undefined ? undefined : Number(part));
  const wall = Date.UTC(year, month - 1, day, hour, minute);
  const back = new Date(wall);
  if (back.getUTCDate() !== day || back.getUTCMonth() !== month - 1 || hour > 23 || minute > 59) return null;
  // The clock time is local: subtract what the team's timezone adds to UTC at that moment.
  const local = at => {
    const part = Object.fromEntries(new Intl.DateTimeFormat('en-US', {timeZone: timezone, hourCycle: 'h23', year: 'numeric',
      month: 'numeric', day: 'numeric', hour: 'numeric', minute: 'numeric'}).formatToParts(at).map(p => [p.type, Number(p.value)]));
    return Date.UTC(part.year, part.month - 1, part.day, part.hour, part.minute);
  };
  let start = wall - (local(wall) - wall);
  start = wall - (local(start) - start);
  // A later date is a deadline or a plan, not the start of a meeting that was already recorded.
  return start <= Number(message.ts) * 1000 ? new Date(start).toISOString() : null;
}

const recordings = [];
for (const message of reply.messages ?? []) {
  if (message.bot_id || message.subtype === 'tombstone') continue;
  const files = (message.files ?? [])
    .filter(file => /^(audio|video)\//.test(file.mimetype ?? '') && file.mode !== 'external')
    // The bot token is sent with the download, so only Slack's own file host is allowed.
    .filter(file => /^https:\/\/files\.slack\.com\//.test(file.url_private ?? ''))
    .map(file => ({url: file.url_private, size: file.size ?? 0, speaker: speaker(message, file)}));
  if (files.length) recordings.push({ts: message.ts, started_at: meetingStart(message), files});
}
return recordings.length ? [{json: {channel: config.channel_id, recordings}}] : [];
