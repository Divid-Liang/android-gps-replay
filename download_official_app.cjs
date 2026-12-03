// Open an isolated, visible browser for the ordinary official download flow.
const { chromium } = require('@playwright/test');
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');

const cache = path.join(__dirname, 'setup-cache');
const source = 'https://dl.tiantiantiaosheng.com/app/crazyrope/android/crazyrope-latest.apk';
const destination = path.join(cache, 'crazyrope-latest.apk');
const expectedSize = 392155194;
// Pinned to the official website object's independently retrieved ETag for 4.1.30.
// The store publishes a different MD5; its value is not a checksum for this URL.
const expectedMD5 = 'a9b01a77ea224337e82d182b9d03b512';
let ownedBrowser;

async function main() {
  fs.mkdirSync(cache, { recursive: true });
  const browser = ownedBrowser = await chromium.launch({ channel: 'chrome', headless: false });
  const context = await browser.newContext({ acceptDownloads: true });
  const page = await context.newPage();
  let resolveDownload;
  const downloaded = new Promise(resolve => { resolveDownload = resolve; });
  page.on('download', resolveDownload);
  await page.goto('https://site.tiantiantiaosheng.com/dl/', { waitUntil: 'domcontentloaded', timeout: 30000 });
  await page.goto(source, { waitUntil: 'domcontentloaded', timeout: 30000 }).catch(error => {
    if (!error.message.includes('ERR_ABORTED') && !error.message.includes('Download is starting')) throw error;
  });
  console.log('Official download browser opened.');
  let download = await Promise.race([downloaded, new Promise(resolve => setTimeout(() => resolve(null), 20000))]);
  if (!download) {
    console.log('Browser URL:', page.url());
    console.log('Browser page:', (await page.locator('body').innerText().catch(() => '')).slice(0, 1200));
    await page.screenshot({ path: path.join(cache, 'official-download-browser.png') }).catch(() => {});
    console.log('WAITING_FOR_OFFICIAL_DOWNLOAD: browser remains open for the normal site flow.');
    download = await Promise.race([downloaded, new Promise(resolve => setTimeout(() => resolve(null), 10 * 60 * 1000))]);
  }
  if (!download) {
    throw new Error('No APK download started. Browser verification may require user action.');
  }
  console.log('Download started:', download.suggestedFilename());
  await download.saveAs(destination);
  const failure = await download.failure();
  if (failure) throw new Error(failure);
  const data = fs.readFileSync(destination);
  const md5 = crypto.createHash('md5').update(data).digest('hex');
  if (data.readUInt32LE(0) !== 0x04034b50) throw new Error('The response is not an APK/ZIP file.');
  if (data.length !== expectedSize || md5 !== expectedMD5) throw new Error('Downloaded file differs from the pinned official website object; do not install yet.');
  fs.writeFileSync(path.join(cache, 'app-download-verification.json'), JSON.stringify({ source, destination, bytes: data.length, md5, officialObjectMD5Matched: true }, null, 2));
  console.log('VERIFIED_APK:', destination, 'bytes:', data.length, 'MD5:', md5);
  await browser.close();
}

main().catch(async error => {
  console.error(error.message);
  process.exitCode = 1;
  if (ownedBrowser) await ownedBrowser.close().catch(() => {});
});
