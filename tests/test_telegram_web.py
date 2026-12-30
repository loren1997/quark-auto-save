import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest

from telegram_web.worker import AUTH_STATE, TelegramWebWorker, WEB_URL


class FakeLocator:
    def __init__(self, page, kind):
        self.page, self.kind = page, kind

    def filter(self, **kwargs):
        return self

    def count(self):
        return int(self.kind != "button")

    def is_visible(self):
        return True

    def is_enabled(self):
        return not getattr(self.page, "password_disabled", False)

    def element_handle(self, **kwargs):
        return self

    def evaluate(self, source):
        self.page.fills.append("")

    def dispose(self):
        pass

    def screenshot(self, **kwargs):
        return b"\x89PNG\r\n\x1a\nfixture"

    def fill(self, value, **kwargs):
        self.page.fills.append(value)

    def press(self, key, **kwargs):
        self.page.presses.append(key)
        self.page.state = "authorized"

    def get_attribute(self, name):
        return ""


class FakePage:
    def __init__(self):
        self.state = "waiting_qr"
        self.urls, self.fills, self.presses, self.threads = [], [], [], []
        self.search_result = {"success": True, "results": [], "archived_count": 9,
                              "partial": False, "progress": {"phase": "complete", "current": 3, "total": 3}}
        self.logout_error = False

    def goto(self, url, **kwargs):
        self.urls.append(url)
        self.threads.append(threading.get_ident())

    def evaluate(self, source, arg=None):
        self.threads.append(threading.get_ident())
        if source == AUTH_STATE:
            return self.state
        if "auth.logOut" in source:
            if self.logout_error:
                raise RuntimeError("private credential must not leak")
            return True
        self.last_search = arg
        return self.search_result

    def locator(self, selector):
        return FakeLocator(self, "password" if "password" in selector else "qr")

    def get_by_role(self, *args, **kwargs):
        return FakeLocator(self, "button")

    def wait_for_function(self, *args, **kwargs):
        return None

    def wait_for_timeout(self, milliseconds):
        self.waited = getattr(self, "waited", []) + [milliseconds]
        if hasattr(self, "on_wait"):
            self.on_wait(milliseconds / 1000)


class FakeContext:
    def __init__(self, page):
        self.pages = [page]
        self.closed = False

    def set_default_timeout(self, value):
        pass

    def close(self):
        self.closed = True


class TelegramWebWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.page = FakePage()
        self.context = FakeContext(self.page)
        self.now = 100.0
        self.page.on_wait = lambda seconds: setattr(self, "now", self.now + seconds)
        self.launches = []

        def factory(path):
            self.launches.append(path)
            return self.context

        self.worker = TelegramWebWorker(self.temp.name, clock=lambda: self.now, browser_factory=factory)

    def tearDown(self):
        self.worker.close()
        self.temp.cleanup()

    def start(self):
        return self.worker.submit("start")

    def authorize(self):
        result = self.start()
        self.page.state = "authorized"
        self.worker.submit("poll", {"id": result["attempt_id"]})

    def test_status_does_not_start_browser_or_expose_qr(self):
        result = self.worker.submit("status")
        self.assertEqual(result["data"]["state"], "disconnected")
        self.assertEqual(self.launches, [])
        self.assertNotIn("qr", result)
        self.assertNotIn("attempt_id", result)

    def test_qr_is_only_returned_by_explicit_attempt(self):
        result = self.start()
        self.assertRegex(result["attempt_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(result["qr"]["id"], result["attempt_id"])
        self.assertTrue(result["qr"]["image"].startswith("data:image/png;base64,"))
        self.assertNotIn("qr", self.worker.submit("status"))
        self.assertEqual(self.page.urls, [WEB_URL])
        self.assertEqual(len(set(self.page.threads)), 1)
        self.assertNotEqual(self.page.threads[0], threading.get_ident())

    def test_replaced_qr_refuses_old_poll_and_password(self):
        old = self.start()["attempt_id"]
        new = self.start()["attempt_id"]
        self.assertNotEqual(old, new)
        self.page.state = "waiting_password"
        self.assertEqual(self.worker.submit("poll", {"id": old})["code"], "STALE_ATTEMPT")
        self.assertEqual(self.worker.submit("password", {"id": old, "password": "secret"})["code"], "STALE_ATTEMPT")
        self.assertEqual(self.page.fills, [])

    def test_password_uses_official_field_only_and_clears_it(self):
        attempt = self.start()["attempt_id"]
        self.page.state = "waiting_password"
        result = self.worker.submit("password", {"id": attempt, "password": "fixture secret"})
        self.assertTrue(result["data"]["authorized"])
        self.assertEqual(self.page.presses, ["Enter"])
        self.assertEqual(self.page.fills, ["fixture secret", ""])
        self.assertNotIn("fixture secret", json.dumps(result))

    def test_password_still_being_verified_is_not_submitted_twice(self):
        attempt = self.start()["attempt_id"]
        self.page.state = "waiting_password"
        self.page.password_disabled = True
        result = self.worker.submit("password", {"id": attempt, "password": "fixture secret"})
        self.assertTrue(result["success"])
        self.assertEqual(result["code"], "PASSWORD_PENDING")
        self.assertEqual(self.page.fills, [])
        self.assertEqual(self.page.presses, [])

    def test_login_expires_and_old_attempt_cannot_revive(self):
        attempt = self.start()["attempt_id"]
        self.now += 301
        result = self.worker.submit("poll", {"id": attempt})
        self.assertEqual(result["data"]["state"], "disconnected")
        self.assertTrue(self.context.closed)
        self.assertNotIn("qr", result)
        self.assertFalse(self.worker.submit("poll", {"id": attempt})["success"])

    def test_search_without_login_never_opens_browser(self):
        result = self.worker.submit("search", {"query": "电视剧"})
        self.assertEqual(result["code"], "AUTH_REQUIRED")
        self.assertEqual(self.launches, [])

    def test_search_budget_and_progress(self):
        self.authorize()
        self.page.search_result["bot"] = {"requests": 1, "links": 2, "pending": 0, "failed": 0}
        result = self.worker.submit("search", {"query": " 测试作品 ", "limit": 300, "timeout": 90})
        self.assertTrue(result["success"])
        self.assertEqual(self.page.last_search, {"query": "测试作品", "limit": 100, "timeout": 45.0})
        self.assertEqual(result["data"]["archived_count"], 9)
        self.assertEqual(result["progress"]["phase"], "complete")
        self.assertEqual(result["bot"]["links"], 2)

    def test_direct_search_uses_read_only_browser_mode(self):
        self.authorize()
        self.worker.submit("search", {"query": "作品", "direct_only": True})
        self.assertIs(self.page.last_search["direct_only"], True)

    def test_flood_wait_skips_following_browser_request(self):
        self.authorize()
        self.page.search_result = {"success": False, "code": "FLOOD_WAIT", "retry_after": 60}
        self.worker.submit("search", {"query": "测试作品"})
        calls = len(self.page.threads)
        result = self.worker.submit("search", {"query": "另一作品"})
        self.assertEqual(result["code"], "FLOOD_WAIT")
        self.assertEqual(len(self.page.threads), calls)

    def test_manual_refresh_is_forwarded_to_browser_without_disabling_rate_limits(self):
        self.authorize()
        self.worker.submit("search", {"query": "作品", "refresh": True, "target_season": 4})
        self.assertTrue(self.page.last_search["refresh"])
        self.assertEqual(self.page.last_search["target_season"], 4)
        self.page.search_result = {"success": False, "code": "FLOOD_WAIT", "retry_after": 60}
        self.worker.submit("search", {"query": "作品", "refresh": True})
        calls = len(self.page.threads)
        result = self.worker.submit("search", {"query": "作品", "refresh": True})
        self.assertEqual(result["code"], "FLOOD_WAIT")
        self.assertEqual(len(self.page.threads), calls)

    def test_search_batches_are_paced_and_wait_counts_against_timeout(self):
        self.authorize()
        self.worker.submit("search", {"query": "作品"})
        result = self.worker.submit("search", {"query": "作品", "timeout": 8})
        self.assertTrue(result["success"])
        self.assertEqual(self.page.waited, [3000])
        self.assertEqual(self.page.last_search["timeout"], 5)
        result = self.worker.submit("search", {"query": "作品", "timeout": 1})
        self.assertEqual(result["code"], "TIMEOUT")
        self.assertEqual(self.page.waited, [3000])

    def test_flood_during_archive_refresh_keeps_last_complete_count(self):
        self.authorize()
        self.page.search_result["archived_count"] = 28
        self.worker.submit("search", {"query": "作品"})
        self.page.search_result = {"success": False, "code": "FLOOD_WAIT", "retry_after": 60,
                                   "archived_count": 5, "progress": {"phase": "archives", "current": 5, "total": 28}}
        result = self.worker.submit("search", {"query": "作品"})
        self.assertEqual(result["data"]["archived_count"], 28)
        self.assertEqual(result["data"]["retry_after"], 60)

    def test_logout_clears_profile_even_when_remote_fails(self):
        self.authorize()
        (Path(self.temp.name) / "browser" / "fixture-session").write_text("private")
        self.page.logout_error = True
        result = self.worker.submit("logout")
        self.assertFalse(result["data"]["authorized"])
        self.assertEqual(result["data"]["state"], "disconnected")
        self.assertEqual(result["code"], "LOGOUT_UNCONFIRMED")
        self.assertFalse((Path(self.temp.name) / "browser").exists())
        self.assertFalse((Path(self.temp.name) / "authorized").exists())
        self.assertNotIn("private credential", json.dumps(result))

    def test_restart_restores_only_previously_authorized_profile(self):
        self.authorize()
        self.worker.close()
        self.context = FakeContext(self.page)
        self.worker = TelegramWebWorker(self.temp.name, browser_factory=lambda path: self.context)
        self.assertFalse(self.worker.submit("status")["data"]["authorized"])
        self.assertIsNone(self.worker._context)
        self.assertTrue(self.worker.submit("search", {"query": "作品"})["data"]["authorized"])

    def test_logout_after_restart_reports_unconfirmed_remote_revocation(self):
        self.authorize()
        self.worker.close()
        self.worker = TelegramWebWorker(self.temp.name, browser_factory=lambda path: self.context)
        result = self.worker.submit("logout")
        self.assertEqual(result["code"], "LOGOUT_UNCONFIRMED")
        self.assertFalse((Path(self.temp.name) / "browser").exists())

    def test_restored_session_waits_for_official_page_initialization(self):
        self.authorize()
        self.worker.close()
        self.page.state = "starting"
        self.page.wait_for_function = lambda *args, **kwargs: setattr(self.page, "state", "authorized")
        self.worker = TelegramWebWorker(self.temp.name, browser_factory=lambda path: FakeContext(self.page))
        result = self.worker.submit("search", {"query": "作品"})
        self.assertTrue(result["success"])
        self.assertTrue(result["data"]["authorized"])

    def test_restored_session_initialization_timeout_keeps_profile(self):
        self.authorize()
        self.worker.close()
        self.page.state = "starting"

        def unavailable(*args, **kwargs):
            raise TimeoutError("fixture only")

        self.page.wait_for_function = unavailable
        self.worker = TelegramWebWorker(self.temp.name, browser_factory=lambda path: FakeContext(self.page))
        result = self.worker.submit("search", {"query": "作品"})
        self.assertEqual(result["code"], "TIMEOUT")
        self.assertTrue((Path(self.temp.name) / "authorized").exists())

    def test_logout_barrier_cancels_queued_start_and_stale_running_result(self):
        entered, release = threading.Event(), threading.Event()
        original = self.worker._start

        def delayed(payload):
            entered.set()
            release.wait(3)
            return original(payload)

        self.worker._start = delayed
        outcomes = []
        running = threading.Thread(target=lambda: outcomes.append(self.worker.submit("start")))
        running.start()
        self.assertTrue(entered.wait(2))
        queued = threading.Thread(target=lambda: outcomes.append(self.worker.submit("start")))
        queued.start()
        # Wait only on the local queue, never real browser or network operations.
        for _ in range(100):
            if self.worker._queue.qsize():
                break
            threading.Event().wait(.005)
        logout = threading.Thread(target=lambda: outcomes.append(self.worker.submit("logout")))
        logout.start()
        for _ in range(100):
            if self.worker._generation:
                break
            threading.Event().wait(.005)
        release.set()
        for thread in (running, queued, logout):
            thread.join(3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(sum(r.get("code") == "STALE_ATTEMPT" for r in outcomes), 2)
        self.assertEqual(self.worker.submit("status")["data"]["state"], "disconnected")
        self.assertIsNone(self.worker._attempt)

    def test_invalid_actions_and_payload_are_rejected(self):
        self.assertFalse(self.worker.submit("eval", {"script": "bad"})["success"])
        self.assertFalse(self.worker.submit("start", ["bad"])["success"])
        self.assertFalse(self.worker.submit("search", {"query": ""})["success"])
        self.assertEqual(self.launches, [])


NODE = shutil.which("node")
ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(NODE, "Node is needed to execute the isolated browser bridge fixtures")
class TelegramArchiveBridgeTests(unittest.TestCase):
    def run_bridge(self, scenario):
        setup = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const bridge = (new Function('return (' + fs.readFileSync(process.argv[1], 'utf8') + '\n)'))();
global.window = global;
global.location = {origin: 'https://web.telegram.org', pathname: '/k/'};
let calls = [];
global.rootScope = {myId: 777, managers: {apiManager: {invokeApi: async (method, params, options) => {
  calls.push({method, params, options});
  if (method==='messages.search' && (!global.validateBotCall || params.peer.channel_id!==3)) {
    assert.equal(params.peer._,'inputPeerChannel');assert.equal(params.limit,20);
    if (global.ordinarySearch) return await global.ordinarySearch(params);
    assert.equal(params.peer.channel_id,3);assert.equal(params.peer.access_hash,'PRIVATE_ACCESS_HASH');
    return {_: 'messages.channelMessages',messages:[]};
  } else if (global.validateBotCall && ['contacts.resolveUsername','messages.startBot','messages.getHistory','messages.search','channels.getMessages'].includes(method)) {
    global.validateBotCall(method, params);
  } else {
    assert.equal(params.folder_id, 1);
    assert.ok(['messages.getDialogs', 'messages.getPinnedDialogs', 'messages.searchGlobal'].includes(method));
  }
  assert.equal(options.floodMaxTimeout, 0);
  return await response(method, params);
}}}};
const user = {_: 'user', id: 1, access_hash: 'PRIVATE_ACCESS_HASH', first_name: 'Friend', username: 'frienduser'};
const chat = {_: 'chat', id: 2, title: 'Archived group'};
const channel = {_: 'channel', id: 3, access_hash: 'PRIVATE_ACCESS_HASH', title: 'Archived channel', username: 'publicchannel'};
const peers = [{_: 'peerUser', user_id: 1}, {_: 'peerChat', chat_id: 2}, {_: 'peerChannel', channel_id: 3}];
const dialog = (peer, folder = 1, id = 9) => ({_: 'dialog', folder_id: folder, peer, top_message: id});
const message = (peer, id, body) => ({_: 'message', peer_id: peer, id, date: 1000-id, message: body});
const allDialogs = () => ({_: 'messages.dialogs', dialogs: peers.map(p=>dialog(p)), messages: [], users:[user], chats:[chat,channel]});
const emptyPinned = () => ({_: 'messages.peerDialogs', dialogs: [], users: [], chats: [], messages: []});
const run = (query='作品', limit=30) => bridge({query,limit,timeout:2});
"""
        script = setup + "\n(async()=>{\n" + scenario + "\nconsole.log('OK');})().catch(e=>{console.error(e);process.exitCode=1;});"
        result = subprocess.run([NODE, "-e", script, str(ROOT / "telegram_web/archive_bridge.js")],
                                capture_output=True, text=True, timeout=15,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OK", result.stdout)

    def test_all_archive_types_and_strict_unarchived_exclusion(self):
        self.run_bridge(r"""
global.response = async method => method==='messages.getPinnedDialogs' ? emptyPinned()
 : method==='messages.getDialogs' ? {...allDialogs(), dialogs:[...peers.map(p=>dialog(p)),dialog({_: 'peerUser',user_id:99},0)]}
 : {_: 'messages.messages', messages:[...peers.map((p,i)=>message(p,i+1,`作品 https://pan.quark.cn/s/abcdef00000${i}`)),
     message({_: 'peerUser',user_id:99},40,'UNARCHIVED_SECRET https://pan.quark.cn/s/abcdef999999')],users:[user],chats:[chat,channel]};
const result=await run();assert.equal(result.archived_count,3);assert.equal(result.results.length,3);
assert.equal(result.results[0].source_url,undefined);assert.equal(result.results[1].source_url,undefined);
assert.equal(result.results[2].source_url,'https://t.me/publicchannel/3');
assert.ok(!JSON.stringify(result).includes('UNARCHIVED_SECRET'));
assert.ok(!JSON.stringify(result).includes('PRIVATE_ACCESS_HASH'));
assert.ok(calls.find(c=>c.method==='messages.getDialogs').params.exclude_pinned);
assert.ok(calls.every(c=>!c.method.includes('readHistory')&&!c.method.includes('join')&&!c.method.includes('send')));
""")

    def test_archive_and_message_pagination_use_all_offsets(self):
        self.run_bridge(r"""
let archivePage=0,searchPage=0;
global.response=async (method,params)=>{
 if(method==='messages.getPinnedDialogs')return emptyPinned();
 if(method==='messages.getDialogs'){
  if(archivePage++===0)return {_: 'messages.dialogsSlice',count:3,dialogs:[dialog(peers[0])],messages:[message(peers[0],9,'metadata')],users:[user],chats:[]};
  assert.equal(params.offset_id,9);assert.equal(params.offset_date,991);assert.equal(params.offset_peer._,'inputPeerUser');return allDialogs();
 }
 if(searchPage++===0)return {_: 'messages.messagesSlice',count:2,next_rate:321,messages:[message(peers[1],20,'作品 https://pan.quark.cn/s/abcdef111111')],users:[],chats:[chat]};
 assert.equal(params.offset_rate,321);assert.equal(params.offset_id,20);assert.equal(params.offset_peer._,'inputPeerChat');
 return {_: 'messages.messages',messages:[message(peers[2],19,'作品 https://pan.quark.cn/s/abcdef222222')],users:[],chats:[channel]};
};
const result=await run();assert.equal(archivePage,2);assert.equal(searchPage,2);assert.equal(result.results.length,2);assert.equal(result.partial,false);
""")

    def test_resource_url_and_copy_buttons_are_indexed_without_clicking(self):
        self.run_bridge(r"""
const post=message(peers[2],12,'作品名 提取码: a1b2');
post.reply_markup={_: 'replyInlineMarkup',rows:[{buttons:[
 {_: 'keyboardButtonUrl',text:'获取资源',url:'https://pan.quark.cn/s/abcdef111111'},
 {_: 'keyboardButtonCopy',text:'复制链接',copy_text:'https://pan.quark.cn/s/abcdef111111'},
 {_: 'keyboardButtonUrl',text:'广告',url:'https://example.com/tracker'},
 {_: 'keyboardButtonCallback',text:'领取',data:'NO_CALLBACK'}]}]};
global.response=async method=>method==='messages.getPinnedDialogs'?emptyPinned():method==='messages.getDialogs'
 ? allDialogs() : {_: 'messages.messages',messages:[post],users:[],chats:[channel]};
const result=await run();assert.equal(result.results.length,1);
assert.equal(result.results[0].url,'https://pan.quark.cn/s/abcdef111111?pwd=a1b2');
assert.deepEqual(calls.map(c=>c.method),['messages.getPinnedDialogs','messages.getDialogs','messages.searchGlobal','messages.search']);
""")

    def run_bot_bridge(self, scenario):
        self.run_bridge(r"""
channel.title='奥斯卡4K蓝光(精品)影视磁力站';
const oscar={_: 'user',id:42,access_hash:'BOT_PRIVATE_HASH',username:'Oscar4KBot',pFlags:{bot:true}};
const botPeer={_: 'peerUser',user_id:42};
const post=message(peers[2],12,'作品 第4季');
post.reply_markup={rows:[{buttons:[{_: 'keyboardButtonUrl',text:'📥 获取资源',url:'tg://resolve?domain=Oscar4KBot&start=get59171'}]}]};
let posts=[post], starts=0, historyReads=0, botResolved=oscar, replyOverride, archived=true, expectedPayload='get59171';
const reply=(id,body,extra={})=>({...message(botPeer,id,body),from_id:botPeer,...extra});
global.validateBotCall=(method,params)=>{
  if(method==='contacts.resolveUsername')assert.equal(params.username,'Oscar4KBot');
  else if(method==='messages.search'){assert.equal(params.peer.channel_id,3);assert.equal(params.limit,20);}
  else if(method==='channels.getMessages'){
    assert.equal(params.channel._,'inputChannel');assert.equal(params.channel.channel_id,3);
    assert.equal(params.channel.access_hash,'PRIVATE_ACCESS_HASH');
    assert.ok(params.id.length<=20);assert.ok(params.id.every(id=>id._==='inputMessageID'&&id.id>0));
  }
  else {assert.equal(params.peer.user_id,42);assert.equal(params.peer.access_hash,'BOT_PRIVATE_HASH');}
  if(method==='messages.startBot'){
    assert.equal(params.bot.user_id,42);assert.equal(params.start_param,expectedPayload);
    assert.match(params.random_id,/^-?\d+$/);
  }
};
global.response=async(method,params)=>{
  if(method==='messages.getPinnedDialogs')return emptyPinned();
  if(method==='messages.getDialogs')return {...allDialogs(),dialogs:archived?allDialogs().dialogs:[]};
  if(method==='messages.search')return {_: 'messages.channelMessages',messages:[]};
  if(method==='messages.searchGlobal')return {_: 'messages.messages',messages:posts,users:[],chats:[channel]};
  if(method==='contacts.resolveUsername')return {peer:botPeer,users:[botResolved]};
  if(method==='messages.startBot'){
    starts++;return {updates:[{_: 'updateNewMessage',message:reply(101,'/start '+params.start_param,{pFlags:{out:true}})}]};
  }
  if(method==='messages.getHistory'){
    historyReads++;
    if(params.limit===1)return {messages:[reply(100,'作品 https://pan.quark.cn/s/OLD000111111')]};
    assert.equal(params.min_id,100);
    return {messages:replyOverride?replyOverride():[reply(102,'#作品 https://pan.quark.cn/s/NEW000111111')]};
  }
  throw Error('unexpected method');
};
""" + scenario)

    def test_current_webk_nested_resource_button_and_reply_types(self):
        self.run_bot_bridge(r"""
post.reply_markup.rows[0].buttons[0]={_: 'keyboardInlineButton',text:'获取资源',
 type:{_: 'inlineButtonTypeUrl',url:'tg://resolve?domain=Oscar4KBot&start=get59171'}};
replyOverride=()=>[reply(102,'#作品', {reply_markup:{rows:[{buttons:[
 {_: 'keyboardInlineButton',text:'获取资源',type:{_: 'inlineButtonTypeUrl',url:'https://pan.quark.cn/s/NEW000111111'}},
 {_: 'keyboardInlineButton',text:'复制链接',type:{_: 'inlineButtonTypeCopy',copy_text:'https://pan.quark.cn/s/NEW000111111'}}]}]}})];
const result=await run();
assert.equal(starts,1);assert.equal(result.bot.buttons,1);assert.equal(result.bot.links,1);
assert.equal(result.results.length,1);assert.equal(result.results[0].url,'https://pan.quark.cn/s/NEW000111111');
assert.equal(result.results[0].source_url,'https://t.me/publicchannel/12');
assert.deepEqual(result.bot.button_rejections,{});
""")

    def test_current_webk_direct_url_and_copy_buttons(self):
        self.run_bridge(r"""
const post=message(peers[2],12,'作品 提取码: a1b2');
post.reply_markup={_: 'replyInlineMarkup',rows:[{_: 'keyboardInlineButtonRow',buttons:[
 {_: 'keyboardInlineButton',text:'获取资源',type:{_: 'inlineButtonTypeUrl',url:'https://pan.quark.cn/s/abcdef111111'}},
 {_: 'keyboardInlineButton',text:'复制链接',type:{_: 'inlineButtonTypeCopy',copy_text:'https://pan.quark.cn/s/abcdef111111'}}]}]};
global.response=async method=>method==='messages.getPinnedDialogs'?emptyPinned():method==='messages.getDialogs'
 ? allDialogs() : {_: 'messages.messages',messages:[post],users:[],chats:[channel]};
const result=await run();assert.equal(result.results.length,1);
assert.equal(result.results[0].url,'https://pan.quark.cn/s/abcdef111111?pwd=a1b2');
assert.equal(calls.length,3);
""")

    def test_current_webk_callback_auth_and_other_targets_are_not_executed(self):
        self.run_bot_bridge(r"""
post.reply_markup.rows[0].buttons=[
 ...['inlineButtonTypeCallback','inlineButtonTypeUrlAuth','inlineButtonTypeWebView'].map(kind=>({
  _: 'keyboardInlineButton',text:'获取资源',url:'tg://resolve?domain=Oscar4KBot&start=get59171',
  type:{_:kind,url:'tg://resolve?domain=Oscar4KBot&start=get59171',data:'get59171'}})),
 {_: 'keyboardInlineButton',text:'获取资源',type:{_: 'inlineButtonTypeUrl',url:'https://t.me/OtherBot?start=get59171'}},
 {_: 'keyboardInlineButton',text:'获取资源',type:{_: 'inlineButtonTypeUrl',url:'https://t.me/Oscar4KBot?startgroup=get59171'}},
 {_: 'keyboardInlineButton',text:'获取资源',type:null},null];
const result=await run();assert.equal(starts,0);assert.equal(result.results.length,0);
assert.deepEqual(result.bot.button_rejections,{not_url:4,other_target:1,other_action:1});
assert.ok(!calls.some(c=>c.method==='contacts.resolveUsername'));
""")

    def test_old_button_cache_rechecks_posts_without_resending_started_bot_request(self):
        self.run_bot_bridge(r"""
channel.title='奥斯卡4K蓝光(精品)影视磁力站';
post.reply_markup.rows[0].buttons[0]={_: 'keyboardInlineButton',text:'获取资源',
 type:{_: 'inlineButtonTypeUrl',url:'tg://resolve?domain=Oscar4KBot&start=get59171'}};
window.__qasArchiveReadState={account:'777',archives:null,searches:new Map([['作品',{
 query:'作品',id:999,channelChecked:'c:3',done:false,used:Date.now(),
 pending:[{peerKey:'c:3',candidate:{title:'旧的无关候选',url:'https://pan.quark.cn/s/STALE0111111'}}]}]]),
 botJobs:new Map([['get59171',{payload:'get59171',created:Date.now(),started:true,baseline:100,requestId:101,polls:0}]])};
const original=response;
global.response=async(method,params)=>method==='messages.search'
 ? {_: 'messages.channelMessages',messages:posts,chats:[channel]}:original(method,params);
const result=await run('作品',1);
assert.equal(starts,0);assert.equal(result.results[0].url,'https://pan.quark.cn/s/NEW000111111');
assert.equal(result.bot.channel_posts,1);assert.equal(result.bot.buttons,1);
assert.equal(window.__qasArchiveReadState.buttonSchema,9);
assert.equal(window.__qasArchiveReadState.searches.get('作品').id,0);
assert.equal(calls.filter(c=>c.method==='messages.searchGlobal').length,1);
""")

    def test_oscar_start_reply_is_prioritized_and_keeps_archived_provenance(self):
        self.run_bot_bridge(r"""
posts.unshift(message(peers[2],15,'作品 https://pan.quark.cn/s/STALE0111111'));
const result=await run('作品',1);
assert.equal(starts,1);assert.equal(result.results[0].url,'https://pan.quark.cn/s/NEW000111111');
assert.equal(result.results[0].title,'作品 第4季');assert.equal(result.results[0].source_url,'https://t.me/publicchannel/12');
assert.equal(result.results[0].datetime,post.date);
assert.equal(result.bot.requests,1);assert.equal(result.bot.links,1);assert.equal(result.partial,true);
assert.ok(!JSON.stringify(result).includes('BOT_PRIVATE_HASH'));assert.ok(!JSON.stringify(result).includes('get59171'));
const second=await run('作品',1);assert.equal(starts,1);assert.equal(second.results[0].url,'https://pan.quark.cn/s/STALE0111111');
""")

    def test_rich_bot_reply_title_code_block_and_page_buttons_are_read(self):
        self.run_bot_bridge(r"""
const plain=text=>({_: 'textPlain',text});
post.message='一念永恒 第四季';
replyOverride=()=>[reply(102,'',{rich_message:{_: 'richMessage',blocks:[
 {_: 'pageBlockHeading1',text:{_: 'textConcat',texts:[plain('一念'),{_: 'textBold',text:plain('永恒')}]}},
 {_: 'pageBlockPreformatted',text:plain('https://pan.quark.cn/s/RICH00111111'),language:''},
 {_: 'pageBlockButtonRow',buttons:[{_: 'pageButton',text:plain('复制链接'),
  type:{_: 'inlineButtonTypeCopy',copy_text:'https://pan.quark.cn/s/RICH00111111'}}]}]}})];
const result=await run('一念永恒');
assert.equal(result.results.length,1);assert.equal(result.results[0].url,'https://pan.quark.cn/s/RICH00111111');
assert.equal(result.results[0].title,'一念永恒 第四季');
assert.equal(result.bot.reply_messages,1);assert.equal(result.bot.reply_rich,1);assert.equal(result.bot.reply_links,1);
assert.equal(historyReads,2);
""")

    def test_rich_direct_posts_in_other_archived_dialogs_need_no_bot(self):
        self.run_bridge(r"""
const plain=text=>({_: 'textPlain',text});
const posts=peers.map((peer,i)=>({...message(peer,10+i,''),rich_message:{_: 'richMessage',blocks:[
 {_: 'pageBlockHeading1',text:plain('作品 第四季')},
 {_: 'pageBlockDetails',title:plain('资源'),blocks:[
  i===0?{_: 'pageBlockParagraph',text:{_: 'textUrl',text:plain('夸克'),url:'https://pan.quark.cn/s/RICH0000000'+i}}:
  i===1?{_: 'pageBlockTable',rows:[{_: 'pageTableRow',cells:[{_: 'pageTableCell',text:plain('https://pan.quark.cn/s/RICH0000000'+i)}]}]}:
  {_: 'pageBlockButtonRow',buttons:[{_: 'pageButton',text:plain('资源'),type:{_: 'inlineButtonTypeUrl',url:'https://pan.quark.cn/s/RICH0000000'+i}}]}]}]}}));
posts.push({...posts[0],peer_id:{_: 'peerChannel',channel_id:99}});
global.response=async method=>method==='messages.getPinnedDialogs'?emptyPinned():method==='messages.getDialogs'
 ? allDialogs():{_: 'messages.messages',messages:posts,users:[user],chats:[chat,channel]};
const result=await run();assert.equal(result.results.length,3);
assert.ok(result.results.every(r=>r.title==='作品 第四季'));
assert.equal(result.progress.global_pages,1);assert.equal(result.progress.global_dialogs,3);assert.equal(result.progress.direct_links,3);
assert.equal(result.bot.requests,0);assert.equal(calls.length,3);
""")

    def test_rich_reply_resource_id_association_rejects_other_and_old_replies(self):
        self.run_bot_bridge(r"""
const rich=(id,resource,extra={})=>reply(id,'',{rich_message:{_: 'richMessage',blocks:[
 {_: 'pageBlockParagraph',text:{_: 'textPlain',text:'资源 ID '+resource}},
 {_: 'pageBlockPreformatted',text:{_: 'textPlain',text:'https://pan.quark.cn/s/ID0000'+resource}}]},...extra});
replyOverride=()=>[rich(99,'59171'),rich(102,'59172'),rich(103,'59171',{from_id:{_: 'peerUser',user_id:43}}),rich(104,'59171')];
const result=await run();assert.equal(result.results.length,1);
assert.equal(result.results[0].url,'https://pan.quark.cn/s/ID000059171');assert.equal(result.bot.reply_links,2);
""")

    def test_global_misses_are_supplemented_by_ordinary_channels_alongside_oscar(self):
        self.run_bot_bridge(r"""
const ordinary=[4,5,6].map(id=>({...channel,id,title:'归档'+id,username:'archive'+id,access_hash:'hash'+id}));
const peer=id=>({_: 'peerChannel',channel_id:id});
const original=response;
global.response=async(method,params)=>{
  if(method==='messages.getDialogs')return {...allDialogs(),dialogs:[...allDialogs().dialogs,...ordinary.map(c=>dialog(peer(c.id)))],
    chats:[chat,channel,...ordinary]};
  if(method==='messages.searchGlobal')return {_: 'messages.messages',messages:[post,
    message(peer(4),45,'作品 https://pan.quark.cn/s/first400001'),
    message(peer(5),35,'无上神帝\n介绍：作品 https://pan.quark.cn/s/other500001')]};
  return original(method,params);
};
const probes=[];
global.ordinarySearch=async params=>{
  const id=params.peer.channel_id;
  assert.equal(params.peer.access_hash,'hash'+id);assert.equal(params.q,'作品');probes.push(id);
  const item=message(peer(id),12,'作品 第4季');
  item.reply_markup={rows:[{buttons:[...post.reply_markup.rows[0].buttons,
    {_: 'keyboardButtonCopy',copy_text:'https://pan.quark.cn/s/direct'+id+'00001'}]}]};
  return {_: 'messages.channelMessages',messages:[item,
    message(peer(4),11,'作品 https://pan.quark.cn/s/forged000001')]};
};
const res=await run('作品',6);
assert.equal(res.success,true);assert.equal(starts,1);assert.deepEqual(probes,[5,6]);
assert.deepEqual(res.results.map(r=>r.url.split('/').pop()),
 ['NEW000111111','first400001','direct500001','direct600001','other500001']);
assert.equal(res.progress.global_dialogs,3);assert.equal(res.progress.direct_dialogs,3);
assert.equal(res.progress.channel_total,3);assert.equal(res.progress.channel_checked,3);
assert.equal(res.progress.channel_pages,2);assert.equal(res.progress.channel_failed,0);
assert.equal(res.bot.button_count,1);assert.equal(res.partial,false);
assert.ok(!JSON.stringify(res).includes('hash6'));
""")

    def test_ordinary_channels_rotate_across_batches_only_within_the_current_archive(self):
        self.run_bridge(r"""
const ordinary=Array.from({length:10},(_,i)=>({...channel,id:i+11,username:'archive'+(i+11),access_hash:'hash'+(i+11)}));
const peer=id=>({_: 'peerChannel',channel_id:id});
let visible=ordinary.slice(0,8);
ordinary[8].pFlags={kicked:true};
global.response=async method=>{
  if(method==='messages.getPinnedDialogs')return {...emptyPinned(),dialogs:[dialog(peer(20),0)],chats:[ordinary[9]]};
  if(method==='messages.getDialogs')return {...allDialogs(),dialogs:[...visible.map(c=>dialog(peer(c.id))),dialog(peer(19))],chats:ordinary};
  assert.equal(method,'messages.searchGlobal');
  return {_: 'messages.messages',messages:[]};
};
const probes=[];
global.ordinarySearch=async params=>{
  const id=params.peer.channel_id;probes.push([id,params.offset_id]);
  if(id===11&&!params.offset_id)return {_: 'messages.channelMessages',count:2,messages:[message(peer(id),12,'作品 无链接')]};
  if(id===12)throw {type:'CHANNEL_PRIVATE'};
  const item=message(peer(id),10,'作品 第4季');
  item.entities=[{_: 'messageEntityTextUrl',url:'https://pan.quark.cn/s/direct'+id+'00001'}];
  item.reply_markup={rows:[{buttons:[{_: 'keyboardButtonUrl',text:'获取资源',url:'https://t.me/Oscar4KBot?start=get12345'}]}]};
  return {_: 'messages.channelMessages',messages:[item]};
};
const a=await run();assert.equal(a.progress.channel_total,8);assert.equal(a.progress.channel_checked,3);
assert.equal(a.progress.channel_failed,1);assert.equal(a.results.length,1);assert.equal(a.partial,true);
visible=visible.filter(c=>c.id!==14);
const b=await run();assert.equal(b.progress.channel_total,7);assert.equal(b.progress.channel_checked,6);
assert.equal(b.results.length,3);assert.equal(b.partial,true);
const c=await run();assert.equal(c.progress.channel_checked,7);assert.equal(c.progress.channel_pages,2);
assert.equal(c.progress.direct_dialogs,6);assert.equal(c.partial,false);assert.equal(c.bot.requests,0);
assert.deepEqual(probes,[[11,0],[12,0],[13,0],[15,0],[16,0],[17,0],[18,0],[11,12]]);
assert.ok(calls.every(c=>['messages.search','messages.searchGlobal','messages.getDialogs','messages.getPinnedDialogs'].includes(c.method)));
""")

    def test_ordinary_channel_budget_rotates_even_when_every_run_refreshes(self):
        self.run_bridge(r"""
const ordinary=Array.from({length:6},(_,i)=>({...channel,id:i+11,access_hash:'hash'+(i+11)}));
global.response=async method=>method==='messages.getPinnedDialogs'?emptyPinned():method==='messages.getDialogs'?
  {...allDialogs(),dialogs:ordinary.map(c=>dialog({_: 'peerChannel',channel_id:c.id})),chats:ordinary}:
  {_: 'messages.messages',messages:[]};
const probes=[];
global.ordinarySearch=async params=>{probes.push(params.peer.channel_id);return {_: 'messages.messages',messages:[]};};
for(let i=0;i<2;i++){
  const r=await bridge({query:'作品',limit:20,timeout:2,refresh:true});
  assert.equal(r.partial,true);assert.equal(r.progress.channel_pages,3);
}
assert.deepEqual(probes,[11,12,13,14,15,16]);
""")

    def test_large_ordinary_backlog_cannot_block_a_new_global_page_or_another_dialog(self):
        self.run_bridge(r"""
let page=0;
global.response=async(method,p)=>{
 if(method==='messages.getPinnedDialogs')return emptyPinned();
 if(method==='messages.getDialogs')return allDialogs();
 assert.equal(method,'messages.searchGlobal');
 if(!page++)return {_: 'messages.messagesSlice',count:101,next_rate:800,messages:
   Array.from({length:100},(_,i)=>message(peers[2],200-i,'作品 https://pan.quark.cn/s/big000000'+i))};
 assert.equal(p.offset_rate,800);assert.equal(p.offset_id,101);
 return {_: 'messages.messages',messages:[message(peers[1],15,'作品 https://pan.quark.cn/s/small000001')]};
};
const first=await run('作品',1);assert.ok(first.results[0].url.endsWith('big0000000'));
const second=await run('作品',1);assert.ok(second.results[0].url.endsWith('small000001'));
assert.equal(page,2);assert.equal(second.progress.direct_dialogs,2);assert.equal(second.partial,true);
""")

    def test_cached_bot_replies_cannot_fill_the_first_page_and_hide_other_archives(self):
        self.run_bot_bridge(r"""
const main=message(peers[1],14,'作品 https://pan.quark.cn/s/GROUP0111111');
posts.push(main);
const first=await run('作品',1);assert.ok(first.results[0].url.endsWith('NEW000111111'));
const refreshed=await bridge({query:'作品',limit:1,timeout:2,refresh:true});
assert.equal(refreshed.progress.global_pages,1);
assert.ok(refreshed.results[0].url.endsWith('GROUP0111111'));assert.equal(starts,1);
assert.equal(refreshed.partial,true);
const next=await run('作品',1);assert.ok(next.results[0].url.endsWith('NEW000111111'));
""")

    def test_ordinary_channel_flood_wait_returns_global_hits_and_makes_no_more_requests(self):
        self.run_bridge(r"""
global.response=async method=>method==='messages.getPinnedDialogs'?emptyPinned():method==='messages.getDialogs'?
  allDialogs():{_: 'messages.messages',messages:[message(peers[0],14,'作品 https://pan.quark.cn/s/GLOBAL011111')]};
global.ordinarySearch=async()=>{throw {type:'FLOOD_WAIT_14'};};
const result=await run();assert.equal(result.code,'FLOOD_WAIT');assert.equal(result.retry_after,14);
assert.equal(result.results.length,1);assert.equal(result.progress.channel_checked,0);
assert.equal(calls.at(-1).method,'messages.search');
""")

    def test_global_cursor_failure_preserves_both_global_and_targeted_links(self):
        self.run_bridge(r"""
global.response=async method=>method==='messages.getPinnedDialogs'?emptyPinned():method==='messages.getDialogs'?
  allDialogs():{_: 'messages.messagesSlice',count:200,messages:[message(peers[0],14,'作品 https://pan.quark.cn/s/GLOBAL011111')]};
global.ordinarySearch=async()=>({_: 'messages.messages',messages:[message(peers[2],13,'作品 https://pan.quark.cn/s/DIRECT011111')]});
const result=await run();assert.equal(result.code,'PAGINATION_FAILED');assert.equal(result.partial,true);
assert.deepEqual(result.results.map(r=>r.url.split('/').pop()),['GLOBAL011111','DIRECT011111']);
assert.equal(result.progress.channel_checked,1);assert.equal(result.progress.channel_pages,1);
""")

    def test_read_only_probe_neither_contacts_bot_nor_uses_or_mutates_regular_result_queue(self):
        self.run_bot_bridge(r"""
posts.push(message(peers[0],13,'作品 https://pan.quark.cn/s/GLOBAL011111'));
const first=await run('作品',1);
assert.equal(first.bot.links,1);assert.equal(first.partial,true);assert.equal(starts,1);
const offset=calls.length;
const probe=await bridge({query:'作品',limit:20,timeout:2,refresh:true,direct_only:true});
assert.equal(probe.success,true);assert.equal(probe.partial,false);assert.equal(probe.bot.channel_archived,1);
assert.equal(probe.bot.requests,0);assert.equal(probe.bot.pending,0);assert.equal(probe.bot.links,0);
assert.deepEqual(probe.results.map(r=>r.url.split('/').pop()),['GLOBAL011111']);
assert.deepEqual(calls.slice(offset).map(c=>c.method),['messages.getPinnedDialogs','messages.getDialogs','messages.searchGlobal']);
const second=await run('作品',1);
assert.equal(second.results[0].url,probe.results[0].url);assert.equal(second.partial,false);
assert.equal(starts,1);assert.equal(calls.filter(c=>c.method==='messages.searchGlobal').length,2);
""")

    def test_pending_bot_reply_does_not_block_other_archived_links(self):
        self.run_bot_bridge(r"""
channel.title='奥斯卡4K蓝光(精品)影视磁力站';
const original=response;
global.response=async(method,params)=>{
 if(method==='messages.search')return {_: 'messages.channelMessages',messages:[post],chats:[channel]};
 if(method==='messages.searchGlobal')return {_: 'messages.messages',messages:[
  message(peers[0],13,'作品 https://pan.quark.cn/s/USER00111111'),
  message(peers[1],14,'作品 https://pan.quark.cn/s/GROUP0111111')],users:[user],chats:[chat]};
 return original(method,params);
};
replyOverride=()=>[reply(102,'请稍候')];
const first=await run();assert.equal(first.results.length,2);assert.equal(first.bot.pending,1);
assert.equal(first.progress.global_dialogs,2);assert.equal(historyReads,2);assert.equal(first.bot.failed,0);
replyOverride=()=>[reply(103,'作品 https://pan.quark.cn/s/NEW000111111')];
const second=await run();assert.equal(second.results.length,1);assert.equal(starts,1);assert.equal(historyReads,3);
""")

    def test_rejected_bot_start_keeps_direct_links_and_can_retry_after_flood(self):
        self.run_bot_bridge(r"""
posts.push(message(peers[1],14,'作品 https://pan.quark.cn/s/GROUP0111111'));
const original=response;let attempts=0;
global.response=async(method,params)=>{
 if(method==='messages.startBot'&&++attempts===1)throw {type:'FLOOD_WAIT_5'};
 return original(method,params);
};
const first=await run();assert.equal(first.code,'FLOOD_WAIT');assert.equal(first.retry_after,5);
assert.equal(first.results.length,1);assert.equal(first.results[0].url,'https://pan.quark.cn/s/GROUP0111111');
assert.equal(window.__qasArchiveReadState.botJobs.get('get59171').started,false);
const clock=Date.now;Date.now=()=>clock()+6000;
const second=await run();assert.equal(second.results.length,1);assert.equal(attempts,2);assert.equal(starts,1);
""")

    def test_rich_html_and_unsafe_page_button_actions_are_not_followed(self):
        self.run_bot_bridge(r"""
post.reply_markup={rows:[]};post.message='作品';
post.rich_message={_: 'richMessage',blocks:[
 {_: 'pageBlockEmbed',html:'https://pan.quark.cn/s/HIDDEN111111'},
 {_: 'pageBlockButtonRow',buttons:[{_: 'pageButton',text:{_: 'textPlain',text:'获取资源'},
  type:{_: 'inlineButtonTypeCallback',data:'get59171',url:'tg://resolve?domain=Oscar4KBot&start=get59171'}}]}]};
post.rich_message.blocks.push({_: 'pageBlockCover',cover:post.rich_message});
const result=await run();assert.equal(starts,0);assert.equal(result.results.length,0);assert.equal(result.success,true);
""")

    def test_oscar_main_button_still_returns_ahead_of_its_own_stale_link_after_global_search(self):
        self.run_bot_bridge(r"""
channel.username='Oscar_4Kmovies';
const original=response;
global.response=async(method,params)=>{
 if(method==='messages.search')return {messages:[post]};
 if(method==='messages.searchGlobal')return {_: 'messages.messages',messages:[message(peers[2],20,'作品 https://pan.quark.cn/s/STALE0111111')]};
 return original(method,params);
};
const result=await run('作品',1);
assert.equal(result.results[0].url,'https://pan.quark.cn/s/NEW000111111');
assert.equal(result.bot.channel_posts,1);assert.equal(result.bot.buttons,1);assert.equal(starts,1);
assert.ok(calls.findIndex(c=>c.method==='messages.searchGlobal') < calls.findIndex(c=>c.method==='messages.search'));
await run('作品',1);assert.equal(calls.filter(c=>c.method==='messages.search').length,1);
""")

    def test_unarchived_oscar_channel_is_never_searched_directly(self):
        self.run_bot_bridge(r"""
channel.username='Oscar_4Kmovies';archived=false;
await run();assert.ok(!calls.some(c=>c.method==='messages.search'));assert.equal(starts,0);
""")

    def test_channel_search_continues_to_edited_post_after_twenty_unrelated_hits(self):
        self.run_bot_bridge(r"""
channel.username='Oscar_4Kmovies';
const original=response, offsets=[];
const unrelated=id=>({...post,id,message:'另一部作品\n推荐：作品'});
global.response=async(method,params)=>{
 if(method==='messages.search'){
   offsets.push(params.offset_id);
   return {_: 'messages.channelMessages',count:23,messages:params.offset_id===0
     ? Array.from({length:20},(_,i)=>unrelated(23-i))
     : [unrelated(3),{...post,id:2,date:100,edit_date:900},unrelated(1)]};
 }
 if(method==='messages.searchGlobal')return {_: 'messages.messages',messages:[
   {...message(peers[1],123,'作品 https://pan.quark.cn/s/OTHER0111111'),date:500,edit_date:800}]};
 return original(method,params);
};
const first=await run();assert.equal(first.partial,true);assert.equal(first.bot.channel_posts,20);
assert.equal(first.results[0].datetime,800);assert.equal(starts,0);
const second=await run();assert.equal(second.partial,false);assert.equal(second.bot.channel_posts,3);
assert.deepEqual(offsets,[0,4]);assert.equal(starts,1);
assert.equal(second.results[0].url,'https://pan.quark.cn/s/NEW000111111');
assert.equal(second.results[0].source_url,'https://t.me/Oscar_4Kmovies/2');
assert.equal(second.results[0].datetime,900);
""")

    def test_search_preview_missing_keyboard_reads_full_archived_post(self):
        self.run_bot_bridge(r"""
channel.title='奥斯卡4K蓝光(精品)影视磁力站';
const preview={...post};delete preview.reply_markup;
const original=response;
global.response=async(method,params)=>{
 if(method==='messages.search')return {messages:[preview]};
 if(method==='channels.getMessages'){
  assert.deepEqual(params.id,[{_: 'inputMessageID',id:12}]);return {messages:[post]};
 }
 return original(method,params);
};
const result=await run('作品',1);
assert.equal(result.bot.details_read,1);assert.equal(result.bot.details_failed,0);
assert.equal(result.bot.button_count,2);assert.equal(result.bot.buttons,1);assert.equal(starts,1);
assert.equal(result.results[0].url,'https://pan.quark.cn/s/NEW000111111');
""")

    def test_message_detail_response_cannot_inject_other_posts_or_channels(self):
        self.run_bot_bridge(r"""
channel.username='Oscar_4Kmovies';
const preview={...post};delete preview.reply_markup;posts=[];
const original=response;
global.response=async(method,params)=>{
 if(method==='messages.search')return {messages:[preview]};
 if(method==='channels.getMessages')return {messages:[{...post,id:99},{...post,peer_id:{_: 'peerChannel',channel_id:999}}]};
 return original(method,params);
};
const result=await run();assert.equal(result.bot.details_read,0);assert.equal(result.bot.details_failed,1);
assert.equal(starts,0);assert.equal(result.results.length,0);
""")

    def test_message_detail_flood_wait_preserves_direct_links_and_stops_before_bot(self):
        self.run_bot_bridge(r"""
channel.username='Oscar_4Kmovies';const preview={...post};delete preview.reply_markup;
const original=response;
global.response=async(method,params)=>{
 if(method==='messages.search')return {messages:[preview]};
 if(method==='messages.searchGlobal')return {_: 'messages.messages',messages:[
   message(peers[1],1,'作品 https://pan.quark.cn/s/DIRECT111111')]};
 if(method==='channels.getMessages')throw {type:'FLOOD_WAIT_45'};
 return original(method,params);
};
const result=await run();assert.equal(result.code,'FLOOD_WAIT');assert.equal(result.retry_after,45);
assert.equal(starts,0);assert.equal(calls.at(-1).method,'channels.getMessages');
assert.equal(result.results[0].url,'https://pan.quark.cn/s/DIRECT111111');
""")

    def test_resource_button_ignores_invisible_spacing_in_label(self):
        self.run_bot_bridge(r"""
post.reply_markup.rows[0].buttons[0].text='📥 获\u200b取 资 源';
const result=await run();assert.equal(starts,1);assert.equal(result.bot.buttons,1);
""")

    def test_archived_oscar_title_and_active_secondary_username_are_recognized(self):
        for identity in ("channel.title='奥斯卡4K蓝光(精品)影视磁力站🍿';delete channel.username;",
                         "delete channel.username;channel.usernames=[{username:'Oscar_4Kmovies',pFlags:{active:true}}];"):
            self.run_bot_bridge(identity + r"""
const original=response;
global.response=async(method,params)=>method==='messages.search'?{messages:[post]}:original(method,params);
const result=await run('作品',1);
assert.equal(result.bot.channel_archived,1);assert.equal(starts,1);
assert.equal(result.results[0].url,'https://pan.quark.cn/s/NEW000111111');
assert.equal(calls.filter(c=>c.method==='messages.searchGlobal').length,1);
""")

    def test_unarchived_oscar_title_and_inactive_username_do_not_authorize_bot(self):
        for identity in ("channel.title='奥斯卡4K蓝光(精品)影视磁力站';archived=false;",
                         "channel.title='普通频道';channel.usernames=[{username:'Oscar_4Kmovies',pFlags:{}}];"):
            self.run_bot_bridge(identity + r"""
const result=await run();assert.equal(result.bot.channel_archived,0);
assert.equal(calls.some(c=>c.method==='messages.search'),archived);assert.equal(starts,0);
assert.ok(!calls.some(c=>c.method==='contacts.resolveUsername'||c.method==='channels.getMessages'));
""")

    def test_oscar_recognition_is_retried_for_unfinished_query_after_metadata_changes(self):
        self.run_bot_bridge(r"""
channel.title='普通频道';
posts=[message(peers[2],11,'作品 https://pan.quark.cn/s/STALE0111111'),
       message(peers[2],10,'作品 https://pan.quark.cn/s/STALE0222222')];
assert.equal((await run('作品',1)).partial,true);assert.equal(starts,0);
channel.title='奥斯卡4K蓝光(精品)影视磁力站';
const original=response;
global.response=async(method,params)=>method==='messages.search'?{messages:[post]}:original(method,params);
const result=await run('作品',1);assert.equal(result.bot.channel_archived,1);assert.equal(starts,1);
assert.equal(result.results[0].url,'https://pan.quark.cn/s/NEW000111111');
""")

    def test_oscar_https_buttons_and_delayed_reply_copy_buttons(self):
        self.run_bot_bridge(r"""
post.reply_markup.rows[0].buttons[0].url='https://t.me/Oscar4KBot?start=get59171';
let polls=0;
replyOverride=()=>++polls===1?[reply(102,'正在获取')]:[reply(102,'#作品',{
 reply_markup:{rows:[{buttons:[{_: 'keyboardButtonCopy',copy_text:'https://pan.quark.cn/s/NEW000111111'}]}]}})];
const first=await run();assert.equal(polls,1);assert.equal(first.bot.pending,1);assert.equal(first.results.length,0);
const result=await run();assert.equal(polls,2);assert.equal(starts,1);assert.equal(result.results.length,1);
""")

    def test_equivalent_telegram_links_do_not_depend_on_button_wording(self):
        self.run_bot_bridge(r"""
const urls=[
 'tg://resolve?domain=Oscar4KBot&start=get59171',
 'tg:resolve?domain=Oscar4KBot&start=get59171',
 'tg://resolve/?domain=Oscar4KBot&start=get59171',
 'https://t.me/Oscar4KBot/?start=get59171',
 'https://telegram.me/Oscar4KBot?start=get59171',
 'http://telegram.dog/Oscar4KBot?start=get59171',
 't.me/Oscar4KBot?start=get59171',
 'https://Oscar4KBot.t.me/?start=get59171',
 'https://t.me/%4fscar4KBot?utm_source=channel&start=get59171#resource'];
for(const url of urls){
 delete window.__qasArchiveReadState;
 post.reply_markup.rows[0].buttons[0]={_: 'keyboardButtonUrl',text:'📥 获取資源',url};
 const before=starts,result=await run();
 assert.equal(starts,before+1,url);assert.equal(result.results.length,1,url);
 assert.equal(result.results[0].url,'https://pan.quark.cn/s/NEW000111111');
}
""")

    def test_channel_buttons_keep_order_without_blocking_global_links(self):
        self.run_bot_bridge(r"""
channel.title='奥斯卡4K蓝光(精品)影视磁力站';
const payloads=['get59171','get59172','get59173'];
posts=payloads.map((payload,i)=>({...post,id:12-i,reply_markup:{rows:[{buttons:[{
 _: 'keyboardButtonUrl',text:'获取资源',url:'https://t.me/Oscar4KBot/?start='+payload}]}]}}));
const original=response,validate=validateBotCall;let current;
global.validateBotCall=(method,params)=>{
 if(method==='messages.startBot')assert.equal(params.start_param,payloads[starts]);
 else validate(method,params);
};
global.response=async(method,params)=>{
 if(method==='messages.search')return {_: 'messages.channelMessages',messages:posts,chats:[channel]};
 if(method==='messages.searchGlobal')return {_: 'messages.messages',messages:[message(peers[2],1,'作品 https://pan.quark.cn/s/STALE0111111')],chats:[channel]};
 if(method==='messages.startBot')current=params.start_param.slice(3);
 return original(method,params);
};
replyOverride=()=>[reply(102,'#作品 https://pan.quark.cn/s/NEW000'+current)];
for(let i=0;i<3;i++){
 const result=await run('作品',6);
 assert.equal(starts,i+1);assert.equal(result.results[0].url,'https://pan.quark.cn/s/NEW000'+payloads[i].slice(3));
 assert.equal(result.results[0].source_url,'https://t.me/publicchannel/'+(12-i));
 assert.equal(result.results.length,i===0?2:1);
 if(i===0)assert.equal(result.results[1].url,'https://pan.quark.cn/s/STALE0111111');
 if(i<2)assert.equal(result.partial,true);
 assert.equal(calls.filter(c=>c.method==='messages.searchGlobal').length,1);
}
""")

    def test_oscar_ignores_old_unrelated_and_forged_replies(self):
        self.run_bot_bridge(r"""
post.message='一念永恒 第4季';
replyOverride=()=>[
 reply(100,'作品 https://pan.quark.cn/s/OLD000111111'),
 reply(102,'其他作品 https://pan.quark.cn/s/OTHER0111111'),
 reply(103,'一念永恒 https://pan.quark.cn/s/FORGED111111',{from_id:{_: 'peerUser',user_id:43}}),
 reply(104,'一念永恒 https://pan.quark.cn/s/OUT000111111',{pFlags:{out:true}}),
 reply(105,'资源 https://pan.quark.cn/s/RIGHT0111111',{reply_to:{reply_to_msg_id:101}})];
const result=await run('一念永恒');assert.equal(result.results.length,1);assert.ok(result.results[0].url.includes('RIGHT0'));
""")

    def test_oscar_uses_post_heading_then_checks_reply_title_and_resource_id(self):
        self.run_bot_bridge(r"""
post.message='[📺 剧集] 诛仙 第4季 (2026) 更新中';
const unrelated={...post,id:15,message:'[🧸动漫] 无上神帝 (2020) 更新至662集\n同类推荐：诛仙',
 reply_markup:{rows:[{buttons:[{_: 'keyboardButtonUrl',url:'https://t.me/Oscar4KBot?start=get99999'}]}]}};
posts.unshift(unrelated);
replyOverride=()=>[
 reply(102,'📺 [2026-11-29] 诛仙 第4季 · ID 60757\nhttps://pan.quark.cn/s/WRONG0111111',{reply_to:{reply_to_msg_id:101}}),
 reply(103,'📺 [2026-11-29] 无上神帝 · ID 59171\n诛仙\nhttps://pan.quark.cn/s/WRONG0222222'),
 reply(106,'📺 [2026-11-29] 诛仙 第三季 · ID 59171\nhttps://pan.quark.cn/s/WRONG0333333'),
 reply(104,'📺 [2026-11-29] 诛仙 第4季 · ID 59171\nhttps://pan.quark.cn/s/RIGHT0111111')];
const result=await run('诛仙');
assert.equal(starts,1);assert.equal(result.bot.buttons,1);
assert.deepEqual(result.results.map(item=>item.url),['https://pan.quark.cn/s/RIGHT0111111']);
""")

    def test_matching_rich_resource_reply_survives_same_url_in_earlier_unrelated_hit(self):
        self.run_bot_bridge(r"""
const url='https://pan.quark.cn/s/44dc39a37aa8', plain=text=>({_: 'textPlain',text});
expectedPayload='get60757';
post.message='[📺 剧集] 诛仙 第4季 (2026) 更新中';
post.date=1795910400;
post.reply_markup.rows[0].buttons[0].url='tg://resolve?domain=Oscar4KBot&start=get60757';
posts.push({...message(peers[1],48,'无上神帝 (2020)\n推荐：诛仙\n'+url),date:1795824000});
const card=(id,work,resource)=>reply(id,'Rich message',{rich_message:{_: 'richMessage',blocks:[
 {_: 'pageBlockPhoto',caption:{_: 'pageCaption',text:{_: 'textEmpty'}}},
 {_: 'pageBlockParagraph',text:{_: 'textConcat',texts:[plain('📺 '),
  {_: 'textUrl',text:plain('[2026-11-29]'),url:'https://t.me/publicchannel/12'},
  {_: 'textBold',text:plain(' '+work+' 第4季')},plain(' · ID '+resource)]}},
 {_: 'pageBlockParagraph',text:plain('资源链接 · 4个')},
 {_: 'pageBlockPreformatted',text:plain(url)},
 {_: 'pageBlockButtonRow',buttons:[{_: 'pageButton',type:{_: 'inlineButtonTypeCopy',copy_text:url}}]}
]},reply_to:{reply_to_msg_id:101}});
replyOverride=()=>[];
const first=await run('诛仙');
assert.equal(first.results.length,1);assert.equal(first.results[0].url,url);
assert.equal(first.results[0].title,'无上神帝 (2020)');assert.equal(first.partial,true);
replyOverride=()=>[card(102,'无上神帝','60757'),card(103,'诛仙','60758'),card(104,'诛仙','60757'),card(105,'诛仙','60757')];
const second=await run('诛仙');assert.equal(starts,1);assert.equal(second.results.length,1);
assert.equal(second.bot.reply_links,4);assert.equal(second.bot.reply_matched,2);
assert.equal(second.bot.links,1);assert.equal(second.bot.reply_duplicates,1);
const hit=second.results[0];assert.equal(hit.url,url);assert.equal(hit.title,'诛仙 第4季 (2026) 更新中');
assert.equal(hit.source_url,'https://t.me/publicchannel/12');assert.equal(hit.datetime,post.date);
assert.ok(hit.content.includes('诛仙 第4季'));assert.equal(second.partial,false);
""")

    def test_actual_channel_headings_authorize_button_while_tags_and_recommendations_do_not(self):
        self.run_bot_bridge(r"""
const titles=['诛仙 第4季 诛仙 最终季 诛仙4 (2026)','诛仙 (2026) 更新至18集'];
for (const [i,title] of titles.entries()){
  delete window.__qasArchiveReadState;
  post.message=i?'[🧸 动漫] '+title:'Rich message';
  post.rich_message=i?undefined:{_: 'richMessage',blocks:[
    {_: 'pageBlockPhoto',caption:{_: 'pageCaption',text:{_: 'textEmpty'}}},
    {_: 'pageBlockHeading1',text:{_: 'textConcat',texts:[
      {_: 'textPlain',text:'[🧸 动漫] '},{_: 'textBold',text:{_: 'textPlain',text:title}}]}},
    {_: 'pageBlockParagraph',text:{_: 'textPlain',text:'更新至 18 集'}}]};
  posts=['[🧸 动漫] 无上神帝 (2020)\n简介：提到诛仙\n#诛仙','🔥 #诛仙 #国漫','[🧸 动漫] #诛仙 #其他作品','推荐：诛仙'].map((text,n)=>({
    ...post,id:30+n,rich_message:undefined,message:text,
    reply_markup:{rows:[{buttons:[{_: 'keyboardButtonUrl',url:'https://t.me/Oscar4KBot?start=get99999'}]}]}}));
  posts.push(post);
  replyOverride=()=>[reply(102,'资源 ID 59171\nhttps://pan.quark.cn/s/CORRECT00001',{reply_to:{reply_to_msg_id:101}})];
  const before=starts,res=await run('诛仙');
  assert.equal(starts,before+1);assert.equal(res.bot.buttons,1);assert.equal(res.results[0].title,title);
  assert.equal(res.results[0].url,'https://pan.quark.cn/s/CORRECT00001');
}
""")

    def test_bot_reply_does_not_assign_channel_title_to_other_links_in_a_list(self):
        self.run_bot_bridge(r"""
post.message='[🧸 动漫] 诛仙 第4季 (2026)';
replyOverride=()=>[reply(102,'诛仙 第4季 · ID 59171 https://pan.quark.cn/s/RIGHT0000001\n无上神帝 https://pan.quark.cn/s/OTHER0000001')];
const res=await run('诛仙');
assert.deepEqual(res.results.map(x=>x.url),['https://pan.quark.cn/s/RIGHT0000001']);
assert.equal(res.results[0].title,'诛仙 第4季 · ID 59171');
""")

    def test_unsupported_or_unarchived_resource_buttons_never_start_a_bot(self):
        self.run_bot_bridge(r"""
const urls=[
 'tg://resolve?domain=OtherBot&start=get59171','tg://resolve?domain=Oscar4KBot&start=pay59171',
 'tg://resolve?domain=Oscar4KBot&start=get59171&start=other',
 'tg://resolve?domain=Oscar4KBot&start=get59171&admin=1',
 'tg://resolve?domain=Oscar4KBot&domain=OtherBot&start=get59171',
 'https://t.me@evil.example/Oscar4KBot?start=get59171',
 'https://t.me/Oscar4KBot?start=get59171&startapp=other',
 'https://t.me/Oscar4KBot?start=get59171&startgroup=get59171',
 'https://t.me/Oscar4KBot?start=get59171%0A',
 'https://t.me/Oscar4KBot/extra?start=get59171',
 'https://t.me.evil.example/Oscar4KBot?start=get59171',
 'https://Oscar4KBot.t.me.evil.example/?start=get59171',
 'https://t.me:8443/Oscar4KBot?start=get59171',
 'not-a-url'];
posts=urls.map((url,i)=>({...post,id:i+1,reply_markup:{rows:[{buttons:[{_: 'keyboardButtonUrl',text:'获取资源',url}]}]}}));
posts.push({...post,peer_id:{_: 'peerChannel',channel_id:99}});
posts.push({...post,id:88,reply_markup:{rows:[{buttons:[{_: 'keyboardButtonCallback',text:'获取资源',data:'NO'}]}]}});
const result=await run();assert.equal(starts,0);assert.equal(result.results.length,0);
assert.ok(!calls.some(c=>c.method==='contacts.resolveUsername'));
assert.deepEqual(result.bot.button_rejections,{other_target:5,invalid_payload:2,other_action:4,invalid_url:3,not_url:1});
""")

    def test_non_bot_resolution_preserves_direct_candidates_and_reports_failure(self):
        self.run_bot_bridge(r"""
botResolved={...oscar,pFlags:{}};
posts.push(message(peers[2],14,'作品 https://pan.quark.cn/s/DIRECT111111'));
const result=await run();assert.equal(starts,0);assert.equal(result.results.length,1);assert.equal(result.bot.failed,1);
""")

    def test_ambiguous_start_timeout_is_not_repeated_and_resumes_reply_read(self):
        self.run_bot_bridge(r"""
const original=response;
global.response=async(method,params)=>{
 if(method==='messages.startBot'){starts++;throw {type:'BUDGET_EXHAUSTED'};}
 return original(method,params);
};
const first=await run();assert.equal(first.code,'BUDGET_EXHAUSTED');assert.equal(first.bot.pending,1);
const second=await run();assert.equal(starts,1);assert.equal(second.results.length,1);
""")

    def test_pending_bot_button_removed_from_archive_is_not_read(self):
        self.run_bot_bridge(r"""
const original=response;
global.response=async(method,params)=>{
 if(method==='messages.startBot'){starts++;throw {type:'BUDGET_EXHAUSTED'};}
 return original(method,params);
};
await run();archived=false;const previous=historyReads;
const result=await run();assert.equal(starts,1);assert.equal(historyReads,previous);assert.equal(result.results.length,0);
""")

    def test_oscar_cache_reuses_reply_then_expires_and_honors_account_change(self):
        self.run_bot_bridge(r"""
await run();await run();assert.equal(starts,1);
const job=window.__qasArchiveReadState.botJobs.get('get59171');job.created-=16*60*1000;
await run();assert.equal(starts,2);
rootScope.myId=778;await run();assert.equal(starts,3);
""")

    def test_oscar_flood_wait_stops_requests_and_account_switch_prevents_start(self):
        self.run_bot_bridge(r"""
const original=response;
global.response=async(method,params)=>{
 if(method==='contacts.resolveUsername')throw {type:'FLOOD_WAIT_30'};
 return original(method,params);
};
const first=await run();assert.equal(first.code,'FLOOD_WAIT');assert.equal(first.retry_after,30);assert.equal(starts,0);
global.response=async(method,params)=>{
 const value=await original(method,params);
 if(method==='contacts.resolveUsername')rootScope.myId=888;
 return value;
};
const second=await run();assert.equal(second.code,'AUTH_REQUIRED');assert.equal(starts,0);
""")

    def test_oscar_pending_replies_resume_without_resending_then_report_exhaustion(self):
        self.run_bot_bridge(r"""
replyOverride=()=>[reply(102,'请稍候')];
const first=await run();assert.equal(first.bot.pending,1);assert.equal(first.partial,true);assert.equal(starts,1);
window.__qasArchiveReadState.botJobs.get('get59171').waitUntil=Date.now()-1;
const second=await run();assert.equal(second.bot.failed,1);assert.equal(second.bot.pending,0);assert.equal(starts,1);
assert.equal(second.partial,false);assert.equal(second.results.length,0);
""")

    def test_forbidden_last_dialog_can_page_to_readable_archive(self):
        self.run_bridge(r"""
let archivePage=0;
const forbidden={...channel, _: 'channelForbidden'};
global.response=async(method,params)=>{
 if(method==='messages.getPinnedDialogs')return emptyPinned();
 if(method==='messages.getDialogs'){
  if(archivePage++===0)return {_: 'messages.dialogsSlice',count:2,dialogs:[dialog(peers[2])],messages:[message(peers[2],9,'metadata')],users:[],chats:[forbidden]};
  assert.equal(params.offset_id,9);assert.equal(params.offset_peer.channel_id,3);
  return {...allDialogs(),dialogs:[dialog(peers[0])],chats:[]};
 }
 return {_: 'messages.messages',messages:[message(peers[2],8,'BLOCKED https://pan.quark.cn/s/abcdef111111'),message(peers[0],7,'作品 https://pan.quark.cn/s/abcdef222222')],users:[user],chats:[forbidden]};
};
const result=await run();assert.equal(result.success,true);assert.equal(archivePage,2);
assert.equal(result.archived_count,1);assert.equal(result.results.length,1);
assert.ok(!JSON.stringify(result).includes('BLOCKED'));
""")

    def test_search_pagination_falls_back_to_last_message_date_without_next_rate(self):
        self.run_bridge(r"""
let page=0;
global.response=async(method,params)=>{
 if(method==='messages.getPinnedDialogs')return emptyPinned();
 if(method==='messages.getDialogs')return allDialogs();
 if(page++===0)return {_: 'messages.messagesSlice',count:2,
   messages:[message(peers[1],20,'作品 https://pan.quark.cn/s/abcdef111111')],users:[],chats:[chat]};
 assert.equal(params.offset_rate,980);assert.equal(params.offset_id,20);
 return {_: 'messages.messages',messages:[message(peers[1],19,'作品 https://pan.quark.cn/s/abcdef222222')],users:[],chats:[chat]};
};
const result=await run();assert.equal(result.results.length,2);assert.equal(result.partial,false);
""")

    def test_small_result_limit_keeps_buffer_and_rechecks_archive(self):
        self.run_bridge(r"""
let removed=false, searches=0;
global.response=async method=>method==='messages.getPinnedDialogs'?emptyPinned():method==='messages.getDialogs'
 ? {...allDialogs(),dialogs:removed?[dialog(peers[0])]:peers.map(p=>dialog(p))}
 : (searches++, {_: 'messages.messages',messages:peers.map((p,i)=>message(p,i+1,`作品 https://pan.quark.cn/s/abcdef00000${i}`)),users:[user],chats:[chat,channel]});
const first=await run('作品',1);assert.equal(first.results.length,1);assert.equal(first.partial,true);
removed=true;const second=await run('作品',1);assert.equal(second.results.length,0);assert.equal(searches,1);assert.equal(second.partial,false);
""")

    def test_query_switch_clears_old_cursor_even_with_incomplete_archive(self):
        self.run_bridge(r"""
window.__qasArchiveReadState={account:'777',archives:{peers:new Map(),pinned:true,complete:false,date:0,id:0,peer:{_:'inputPeerEmpty'},total:0,cursor:''},
 searches:new Map([['OLD',{query:'OLD',id:987,peer:{_: 'inputPeerUser',user_id:1},rate:55,pending:[{peerKey:'u:1',candidate:{title:'OLD_SECRET',url:'bad'}}],urls:new Set(),done:false,used:Date.now()}]])};
global.response=async(method,params)=>{
 if(method==='messages.getDialogs')return allDialogs();
 assert.equal(method,'messages.searchGlobal');assert.equal(params.q,'NEW');assert.equal(params.offset_id,0);assert.equal(params.offset_rate,0);
 return {_: 'messages.messages',messages:[],users:[],chats:[]};
};
const result=await run('NEW');assert.ok(!JSON.stringify(result).includes('OLD_SECRET'));assert.equal(result.partial,false);
""")

    def test_archive_failure_never_falls_back_to_unscoped_search(self):
        self.run_bridge(r"""
global.response=async method=>{if(method==='messages.getPinnedDialogs')return emptyPinned();throw {type:'FLOOD_WAIT_25'};};
const result=await run();assert.equal(result.code,'FLOOD_WAIT');assert.equal(result.retry_after,25);assert.equal(result.results.length,0);
assert.equal(calls.some(c=>c.method==='messages.searchGlobal'),false);
""")

    def test_hidden_links_are_extracted_without_query_as_title(self):
        self.run_bridge(r"""
global.response=async method=>method==='messages.getPinnedDialogs'?emptyPinned():method==='messages.getDialogs'?allDialogs()
 :{_: 'messages.messages',messages:[{...message(peers[0],1,'Actual release title'),entities:[{_: 'messageEntityTextUrl',url:'https://pan.quark.cn/s/abcdef123456'}]}],users:[user],chats:[]};
const result=await run('SEARCH TERM');assert.equal(result.results[0].title,'Actual release title');assert.equal(result.results[0].url,'https://pan.quark.cn/s/abcdef123456');
""")

    def test_multiple_queries_keep_separate_resume_buffers(self):
        self.run_bridge(r"""
let searches=0;
global.response=async(method,params)=>method==='messages.getPinnedDialogs'?emptyPinned():method==='messages.getDialogs'?allDialogs()
 : (searches++, {_: 'messages.messages',messages:[message(peers[0],1,`${params.q} https://pan.quark.cn/s/${params.q}000001`),message(peers[0],2,`${params.q} https://pan.quark.cn/s/${params.q}000002`)],users:[user],chats:[]});
const a=await run('AAAAAA',1);const b=await run('BBBBBB',1);const resumed=await run('AAAAAA',1);
assert.equal(searches,2);assert.equal(resumed.results[0].url,'https://pan.quark.cn/s/AAAAAA000002');
assert.ok(!JSON.stringify(resumed.results).includes('BBBBBB'));assert.equal(resumed.partial,false);
""")

    def test_access_code_and_selected_subfolder_are_preserved(self):
        self.run_bridge(r"""
global.response=async method=>method==='messages.getPinnedDialogs'?emptyPinned():method==='messages.getDialogs'?allDialogs()
 :{_: 'messages.messages',messages:[message(peers[0],1,'作品 https://pan.quark.cn/s/abcdef123456?pwd=ABCD#/list/share/subfolder'),message(peers[0],2,'作品 https://pan.quark.cn/s/abcdef222222 提取码：X9Y8')],users:[user],chats:[]};
const result=await run();assert.equal(result.results[0].url,'https://pan.quark.cn/s/abcdef123456?pwd=ABCD#/list/share/subfolder');
assert.equal(result.results[1].url,'https://pan.quark.cn/s/abcdef222222?pwd=X9Y8');
""")

    def test_multi_share_message_never_assigns_first_access_code_to_every_share(self):
        self.run_bridge(r"""
global.response=async method=>method==='messages.getPinnedDialogs'?emptyPinned():method==='messages.getDialogs'?allDialogs()
 :{_: 'messages.messages',messages:[message(peers[0],1,'作品 A https://pan.quark.cn/s/abcdef111111 提取码AAAA\n作品 B https://pan.quark.cn/s/abcdef222222 提取码BBBB')],users:[user],chats:[]};
const result=await run();assert.equal(result.results.length,2);assert.ok(result.results.every(r=>!r.url.includes('pwd=')));
""")

    def test_large_multi_work_index_keeps_only_own_introduction_before_truncation(self):
        self.run_bridge(r"""
const body=Array.from({length:852},(_,i)=>`${i===810?'大王饶命':'其他作品'+i} https://pan.quark.cn/s/INDEX${String(i).padStart(7,'0')}`).join('\n');
global.response=async method=>method==='messages.getPinnedDialogs'?emptyPinned():method==='messages.getDialogs'?allDialogs()
 :{_: 'messages.messages',messages:[message(peers[0],1,body)],users:[user],chats:[]};
const result=await run('大王饶命',6);
assert.equal(result.results.length,1);assert.equal(result.results[0].url,'https://pan.quark.cn/s/INDEX0000810');
assert.equal(result.results[0].title,'大王饶命');assert.equal(result.results[0].content,'大王饶命');
assert.equal(result.progress.direct_links,1);assert.equal(result.partial,false);
""")

    def test_multi_work_same_share_folder_fragments_are_kept_separate(self):
        self.run_bridge(r"""
const root='https://pan.quark.cn/s/SHARED000001#/list/share/';
const post=message(peers[0],13,'无上神帝 '+root+'aaaaaaaa\n诛仙 '+root+'bbbbbbbb');
global.response=async method=>method==='messages.getPinnedDialogs'?emptyPinned():method==='messages.getDialogs'?allDialogs()
 :{_: 'messages.messages',messages:[post],users:[user],chats:[]};
const result=await run('诛仙');assert.deepEqual(result.results.map(item=>item.url),[root+'bbbbbbbb']);
""")

    def test_multi_work_hidden_links_are_associated_using_entity_offsets(self):
        self.run_bridge(r"""
const post=message(peers[0],1,'其他作品\n大王饶命');
post.entities=[{_: 'messageEntityTextUrl',offset:0,length:4,url:'https://pan.quark.cn/s/OTHER0000001'},
 {_: 'messageEntityTextUrl',offset:5,length:4,url:'https://pan.quark.cn/s/RIGHT0000001'}];
global.response=async method=>method==='messages.getPinnedDialogs'?emptyPinned():method==='messages.getDialogs'?allDialogs()
 :{_: 'messages.messages',messages:[post],users:[user],chats:[]};
const result=await run('大王饶命');assert.equal(result.results.length,1);
assert.equal(result.results[0].title,'大王饶命');assert.equal(result.results[0].url,'https://pan.quark.cn/s/RIGHT0000001');
""")

    def test_multi_work_quark_link_on_recommendation_line_keeps_its_own_heading(self):
        self.run_bridge(r"""
const root='https://pan.quark.cn/s/SHARED000001#/list/share/';
const body='无上神帝\n简介：今日推荐\n诛仙 '+root+'aaaaaaaa\n诛仙 第四季\n#推荐 #无上神帝\n链接：'+root+'bbbbbbbb';
global.response=async method=>method==='messages.getPinnedDialogs'?emptyPinned():method==='messages.getDialogs'?allDialogs()
 :{_: 'messages.messages',messages:[message(peers[0],13,body)],users:[user],chats:[]};
const result=await run('诛仙');
assert.deepEqual(result.results.map(item=>[item.title,item.url]),[['诛仙 第四季',root+'bbbbbbbb']]);
""")

    def test_rich_index_does_not_assign_a_previous_works_description_to_next_link(self):
        self.run_bridge(r"""
const plain=text=>({_: 'textPlain',text});
const post=message(peers[0],1,'');
post.rich_message={_: 'richMessage',blocks:[
 {_: 'pageBlockParagraph',text:{_: 'textUrl',text:plain('大王饶命'),url:'https://pan.quark.cn/s/RIGHT0000001'}},
 {_: 'pageBlockParagraph',text:plain('大王饶命介绍：其他说明')},
 {_: 'pageBlockParagraph',text:{_: 'textUrl',text:plain('其他作品'),url:'https://pan.quark.cn/s/OTHER0000001'}}]};
global.response=async method=>method==='messages.getPinnedDialogs'?emptyPinned():method==='messages.getDialogs'?allDialogs()
 :{_: 'messages.messages',messages:[post],users:[user],chats:[]};
const result=await run('大王饶命');assert.equal(result.results.length,1);
assert.equal(result.results[0].url,'https://pan.quark.cn/s/RIGHT0000001');assert.equal(result.results[0].title,'大王饶命');
""")

    def test_restricted_kicked_and_deleted_archived_peers_are_excluded(self):
        self.run_bridge(r"""
user.pFlags={deleted:true};chat.pFlags={kicked:true};channel.pFlags={restricted:true};
global.response=async method=>method==='messages.getPinnedDialogs'?emptyPinned():allDialogs();
const result=await run();assert.equal(result.archived_count,0);assert.equal(result.results.length,0);
assert.equal(calls.some(c=>c.method==='messages.searchGlobal'),false);
""")

    def test_resume_cache_is_bounded_and_expired_entries_restart(self):
        self.run_bridge(r"""
let searches=0;
global.response=async(method,params)=>method==='messages.getPinnedDialogs'?emptyPinned():method==='messages.getDialogs'?allDialogs()
 : (searches++,{_: 'messages.messages',messages:[message(peers[0],1,'作品 https://pan.quark.cn/s/abcdef111111'),message(peers[0],2,'作品 https://pan.quark.cn/s/abcdef222222')],users:[user],chats:[]});
for(let i=0;i<22;i++)await run('title '+i,1);
assert.equal(window.__qasArchiveReadState.searches.size,20);
assert.equal(window.__qasArchiveReadState.searches.has('title 0'),false);
window.__qasArchiveReadState.searches.get('title 21').used=0;
await run('title 21',1);assert.equal(searches,23);
""")

    def test_unfinished_archive_search_resumes_at_next_weekly_run(self):
        self.run_bridge(r"""
let searches=0;
global.response=async method=>method==='messages.getPinnedDialogs'?emptyPinned():method==='messages.getDialogs'
 ? allDialogs() : (searches++,{_: 'messages.messages',messages:[
 message(peers[0],1,'作品 https://pan.quark.cn/s/abcdef111111'),
 message(peers[0],2,'作品 https://pan.quark.cn/s/abcdef222222')],users:[user],chats:[]});
await run('作品',1);
window.__qasArchiveReadState.searches.get('作品').used-=7*24*60*60*1000;
const result=await run('作品',1);
assert.equal(searches,1);assert.equal(result.results[0].url,'https://pan.quark.cn/s/abcdef222222');
""")

    def test_manual_refresh_restarts_from_latest_posts_and_preserves_bot_jobs(self):
        self.run_bridge(r"""
let searches=0;
global.response=async method=>method==='messages.getPinnedDialogs'?emptyPinned():method==='messages.getDialogs'
 ? allDialogs() : (searches++,{_: 'messages.messages',messages: searches===1 ? [
 message(peers[0],1,'作品 https://pan.quark.cn/s/abcdef111111'),
 message(peers[0],2,'作品 https://pan.quark.cn/s/abcdef222222')]:[
 {...message(peers[0],3,'作品 https://pan.quark.cn/s/newest333333'),date:1795305600}],users:[user],chats:[]});
await run('作品',1);
window.__qasArchiveReadState.botJobs.set('get59171',{created:Date.now(),started:true});
const result=await bridge({query:'作品',limit:1,timeout:2,refresh:true});
assert.equal(searches,2);assert.equal(result.results[0].url,'https://pan.quark.cn/s/newest333333');
assert.equal(result.results[0].datetime,1795305600);
assert.equal(window.__qasArchiveReadState.botJobs.get('get59171').started,true);
""")

    def test_refresh_checks_new_posts_and_resumes_unread_matching_season_buttons(self):
        self.run_bot_bridge(r"""
const makePost=(date,season,buttons)=>({...post,id:date,date,message:'作品'+season,
 reply_markup:{rows:[{buttons:buttons.map(([label,n])=>({_: 'keyboardButtonUrl',text:label,
 url:'https://t.me/Oscar4KBot?start=get'+n}))}]}});
posts=[makePost(50,' 第三季',[['获取资源',51]]),makePost(45,'',[['获取资源',45]]),
 makePost(40,' 第四季',[['相关推荐',39],['📥 获取资源',40]])];
const get=refresh=>bridge({query:'作品',target_season:4,refresh,limit:40,timeout:2});
replyOverride=()=>[reply(102,'作品 ID '+expectedPayload.slice(3)+'\nhttps://pan.quark.cn/s/hit000000'+expectedPayload.slice(3))];
expectedPayload='get40';
const first=await get(true);assert.equal(first.results[0].url,'https://pan.quark.cn/s/hit00000040');
assert.equal(first.bot.pending,2);
window.__qasArchiveReadState.botJobs.clear(); // A subsequent run can be days later.
posts=[makePost(70,' 第4季',[['获取资源',70]])];
expectedPayload='get70';
const second=await get(true);
assert.deepEqual(new Set(second.results.map(r=>r.url)),new Set(['https://pan.quark.cn/s/hit00000040','https://pan.quark.cn/s/hit00000070']));
assert.equal(second.bot.pending,2);
posts=[makePost(80,' 第4季',[['获取资源',80]])];
window.__qasArchiveReadState.botJobs.set('get80',{created:Date.now(),failed:true});
assert.equal((await get(true)).bot.failed,1);
window.__qasArchiveReadState.botJobs.get('get80').created-=16*60*1000;
expectedPayload='get80';assert.ok((await get(true)).results.some(r=>r.url.endsWith('hit00000080')));
posts=[];expectedPayload='get39';
const third=await get(true);assert.equal(third.bot.pending,1);
expectedPayload='get45';const last=await get(false);
assert.equal(last.results[0].url,'https://pan.quark.cn/s/hit00000045');
assert.equal(starts,5);
""")

    def test_refresh_updates_time_for_existing_bot_resource_without_duplicate_start(self):
        self.run_bot_bridge(r"""
const direct=message(peers[1],70,'作品 https://pan.quark.cn/s/abcdef111111');
posts.push(direct);
const first=await run('作品',1);assert.equal(first.partial,true);assert.equal(first.results[0].datetime,post.date);
post.edit_date=10000;
const second=await bridge({query:'作品',limit:10,timeout:2,refresh:true});
assert.ok(second.results.some(hit=>hit.url.endsWith('NEW000111111')&&hit.datetime===10000));
assert.equal(starts,1);
""")

    def test_refresh_rereads_completed_bot_reply_that_predates_a_post_edit(self):
        self.run_bot_bridge(r"""
posts.push(message(peers[1],70,'作品 https://pan.quark.cn/s/abcdef111111'));
const now=Date.now();Date.now=()=>now-10000;
const first=await run('作品',1);assert.equal(first.partial,true);assert.equal(starts,1);
Date.now=()=>now;
post.edit_date=Math.floor((now-2000)/1000);
replyOverride=()=>[reply(102,'作品 ID 59171\nhttps://pan.quark.cn/s/revised111111')];
const second=await bridge({query:'作品',limit:10,timeout:2,refresh:true});
assert.ok(second.results.some(hit=>hit.url.endsWith('revised111111')&&hit.datetime===post.edit_date));
assert.equal(starts,2);
""")

    def test_account_switch_during_call_drops_payload(self):
        self.run_bridge(r"""
global.response=async()=>{rootScope.myId=888;return allDialogs();};
const result=await run();assert.equal(result.code,'AUTH_REQUIRED');assert.equal(result.results.length,0);
""")

    def test_wrong_origin_never_calls_bridge(self):
        self.run_bridge(r"""
location.origin='https://example.test';global.response=async()=>{throw Error('must not call');};
const result=await run();assert.equal(result.code,'BRIDGE_UNAVAILABLE');assert.equal(calls.length,0);
""")


if __name__ == "__main__":
    unittest.main()
