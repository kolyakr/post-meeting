// Turn the downloaded files into the same request the upload form produces.
const files = $('Select files').all();
const config = $('Load delivery configuration').first().json.config;
const {roster, timezone} = config.slack_intake;
const tracks = [];
for (const [index, item] of $input.all().entries()) {
  const file = item.binary?.data;
  // Without files:read Slack answers with its sign-in page instead of the file.
  if (!file || /^text\/html/.test(file.mimeType ?? '')) throw new Error('Slack did not return the file; check the files:read permission');
  const data = await this.helpers.getBinaryDataBuffer(index, 'data');
  tracks.push({speaker: files[index].json.speaker, data: data.toString('base64')});
}
const started_at = files[0].json.started_at ?? new Date(Number(files[0].json.ts) * 1000).toISOString();
return [{json: {recording: {metadata: {started_at, timezone, roster}, tracks},
  team_id: config.team_id, channel_id: config.channel_id, assignable_users: config.assignable_users}}];
