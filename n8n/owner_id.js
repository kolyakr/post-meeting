// Print the ID of the local n8n owner, who reviews unclear commitments by default.
const sqlite3 = require(require.resolve('sqlite3', {paths: ['/usr/local/lib/node_modules/n8n']}));
const database = new sqlite3.Database('/home/node/.n8n/database.sqlite', sqlite3.OPEN_READONLY);
database.get("SELECT id, email FROM user WHERE roleSlug = 'global:owner'", (error, owner) => {
  if (error || !owner?.email) {
    console.error('Open http://localhost:15678 and create the local n8n account first');
    process.exit(1);
  }
  console.log(owner.id);
});
