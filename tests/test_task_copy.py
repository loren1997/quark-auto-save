"""Exercise the actual task copy/import handlers without accessing the system clipboard."""
from pathlib import Path
import shutil
import subprocess
import unittest


NODE = shutil.which("node")
TEMPLATE = Path(__file__).resolve().parents[1] / "app/templates/index.html"


@unittest.skipUnless(NODE, "Node is needed for the task editor fixture")
class TaskCopyTests(unittest.TestCase):
    def test_copy_and_legacy_import_are_independent_of_original_subscription(self):
        script = r"""
const assert = require('node:assert/strict');
const html = require('node:fs').readFileSync(process.argv[1], 'utf8');
const methods = html.slice(html.indexOf('taskCopy(source) {'), html.indexOf('showToast(message, type ='));
let clipboard;
const app = new Function('navigator', 'setTimeout', 'return ({' + methods + '})')(
    {clipboard: {readText: async () => clipboard}}, () => {});
const settings = {
    taskname: '我们生活在南京 (2026)', shareurl: 'https://test.invalid/s/example', savepath: '/cartoon',
    runweek: [1, 4], enddate: '2027-01-31', pattern: '(?i).*\\.(?:mp4|mkv)$',
    replace: '{TASKNAME} S01E{EXX}.{EXT}', update_subdir: '^(4K|原盘)$', ignore_extension: false,
    auto_repair: false, update_subdir_resave_mode: false,
    addition: {aria2: {auto_download: true, download_existing: false, save_path: 'cartoon'},
               emby: {media_id: '', try_match: true}}
};
const source = JSON.parse(JSON.stringify(settings));
for (const name of ['bind', 'resource_id', 'resource_type', 'search_aliases', 'discovery_premiere_year',
                    'upgrade_pending', 'upgrade_cleanup', 'rename_pending', 'aria2_tracking', 'aria2_video_sizes',
                    'aria2_pending', 'aria2_pending_dirs', 'aria2_pending_upgrades', 'aria2_tls_failures',
                    'startfid', 'repair_history', 'shareurl_ban']) source[name] = 'old';
source.addition.aria2.download_existing = true;
source.addition.emby.media_id = 'old';
const legacy = JSON.stringify(source);
app.formData = {tasklist: [source]};
app.newTask = {addition: {aria2: {auto_download: true}}, runweek: [1,2,3,4,5,6,7]};
app.copyText = (text, done) => {clipboard = text; done();};
app.showToast = (_, type) => assert.equal(type, 'success');
(async () => {
    app.copyTaskToClipboard(0);
    assert.deepEqual(JSON.parse(clipboard), settings);
    for (const text of [clipboard, legacy]) {
        clipboard = text;
        await app.addTaskForClipboard();
        const copy = app.formData.tasklist.at(-1);
        assert.deepEqual(copy, settings);
        copy.taskname = '梦响年代 (2026)';
        copy.runweek.push(6);
        copy.addition.aria2.auto_download = false;
        assert.equal(JSON.stringify(source), legacy);
    }
    // Older versions omitted plugin settings on export.
    clipboard = JSON.stringify({taskname: '作品', pattern: '$TV'});
    await app.addTaskForClipboard();
    const copy = app.formData.tasklist.at(-1);
    assert.equal(copy.pattern, '$TV');
    copy.addition.aria2.auto_download = false;
    copy.runweek.pop();
    assert.ok(app.newTask.addition.aria2.auto_download);
    assert.equal(app.newTask.runweek.length, 7);
    console.log('OK');
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
        result = subprocess.run([NODE, "-e", script, str(TEMPLATE)], capture_output=True,
                                encoding="utf-8", timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OK", result.stdout)
