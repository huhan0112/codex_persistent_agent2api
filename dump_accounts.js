// Decrypt Codex pool account rows (raw DB rows passed via RAW_ROWS_FILE JSON array) -> JSON on stdout
const fs = require('fs');
const crypto = require('crypto');
const path = require('path');

const os = require('os');
const HOME = process.env.USERPROFILE || process.env.HOME || os.homedir();
const keyPath = path.join(HOME, '.agent2api', 'account.key');
const rows = JSON.parse(fs.readFileSync(process.env.RAW_ROWS_FILE, 'utf8'));

const key = fs.readFileSync(keyPath);
const out = [];
for (const s of rows) {
  try {
    const buf = Buffer.from(String(s).replace(/^enc1:/, ''), 'base64');
    const iv = buf.subarray(0, 12), tag = buf.subarray(buf.length - 16), ct = buf.subarray(12, buf.length - 16);
    const d = crypto.createDecipheriv('aes-256-gcm', key, iv);
    d.setAuthTag(tag);
    const j = JSON.parse(Buffer.concat([d.update(ct), d.final()]).toString('utf8'));
    const sec = j.pluginSecret || {};
    const pub = j.pluginPublic || {};
    out.push({
      email: j.name,
      priority: j.priority || 99,
      accountId: sec.accountId,
      accessToken: sec.accessToken,
      expiresAt: sec.expiresAt || (pub && pub.expiresAt) || 0,
      needsRelogin: !!pub.needsRelogin,
      reloginReason: pub.needsReloginReason || "",
      canRefresh: pub.canRefresh !== false,
      hasRefresh: !!sec.refreshToken,
      planType: sec.planType || pub.planName || "",
    });
  } catch (e) {
    console.error('decrypt failed:', e.message);
  }
}
out.sort((a, b) => a.priority - b.priority);
process.stdout.write(JSON.stringify(out));
