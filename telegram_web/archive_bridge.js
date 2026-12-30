// Executed only in the already authenticated official WebK page. No credentials leave it.
async ({query, limit, timeout, refresh = false, target_season = null, direct_only = false}) => {
  if (location.origin !== 'https://web.telegram.org' || location.pathname !== '/k/') {
    return {success: false, code: 'BRIDGE_UNAVAILABLE'};
  }
  const root = window.rootScope;
  const api = root?.managers?.apiManager;
  if (!root?.myId || !api?.invokeApi) return {success: false, code: 'AUTH_REQUIRED'};
  const account = String(root.myId);
  const until = Date.now() + Math.max(1000, Math.min(45000, timeout * 1000));
  const key = peer => peer?._ === 'peerUser' ? `u:${peer.user_id}`
    : peer?._ === 'peerChat' ? `g:${peer.chat_id}`
      : peer?._ === 'peerChannel' ? `c:${peer.channel_id}` : '';
  const state = window.__qasArchiveReadState ||= {account, archives: null, searches: new Map()};
  if (state.account !== account) {
    state.account = account;
    state.archives = null;
    state.searches = new Map();
    state.directSearches = new Map();
    state.botJobs = new Map();
  }
  // Old searches used a single queue for archive links and bot replies.
  if (state.buttonSchema !== 9) {
    state.searches = new Map();
    state.directSearches = new Map();
    state.buttonSchema = 9;
    for (const job of state.botJobs?.values() || []) {
      if (job.started) { delete job.replies; job.failed = false; job.polls = 0; job.waitUntil = Date.now() + 45000; }
    }
  }
  const botJobs = state.botJobs ||= new Map();
  for (const [payload, job] of botJobs) {
    if (job.created < Date.now() - 15 * 60 * 1000) botJobs.delete(payload);
  }
  // A read-only probe must neither consume a task's queue nor replay its cached bot replies.
  const searches = direct_only ? state.directSearches : state.searches;
  const searchKey = target_season === null ? query : JSON.stringify([query, target_season]);
  for (const [name, cached] of searches) {
    // Unfinished pages must survive daily/weekly runs; the cache still holds at most 20 queries.
    if (cached.used < Date.now() - 14 * 24 * 60 * 60 * 1000 || cached.done) searches.delete(name);
  }
  let search = searches.get(searchKey);
  if (search) {
    searches.delete(searchKey);
    searches.set(searchKey, search);
    search.used = Date.now();
    if (refresh) search.refreshRequested = true;
  }
  const empty = () => ({_: 'inputPeerEmpty'});
  const results = [];
  let phase = 'archives';
  let archive = state.archives;
  let botPeer, activeJob, detailRequest;
  let botChecked = false;
  let globalPages = 0, directLinks = 0, channelPages = 0;
  const globalDialogs = new Set(), richCache = new WeakMap();
  const bot = {requests: 0, links: 0, pending: 0, failed: 0, channel_posts: 0, buttons: 0, channel_archived: 0,
    details_read: 0, details_failed: 0, button_count: 0, button_rejections: {},
    reply_messages: 0, reply_rich: 0, reply_links: 0, reply_matched: 0, reply_duplicates: 0};
  const isOscarChannel = entity => entity.input._ === 'inputPeerChannel' && (
    [entity.username, ...(entity.usernames || [])].some(name => name?.toLowerCase() === 'oscar_4kmovies')
    || /奥斯卡.*(?:4k|蓝光).*(?:影视|磁力)/i.test(String(entity.title || '').normalize('NFKC')));
  function assertAccount() {
    if (String(window.rootScope?.myId) !== account) throw {type: 'ACCOUNT_CHANGED'};
  }
  async function invoke(method, params) {
    assertAccount();
    const archiveRead = ['messages.getDialogs', 'messages.getPinnedDialogs', 'messages.searchGlobal'].includes(method)
      && params.folder_id === 1;
    // Only a validated archived resource button can authorize this one bot's private history/start.
    const botRead = !direct_only && activeJob && (method === 'contacts.resolveUsername' && params.username === 'Oscar4KBot'
      || botPeer && params.peer?._ === 'inputPeerUser' && params.peer.user_id === botPeer.user_id
        && params.peer.access_hash === botPeer.access_hash && (method === 'messages.getHistory'
          || method === 'messages.startBot' && params.start_param === activeJob.payload
            && params.bot?._ === 'inputUser' && params.bot.user_id === botPeer.user_id
            && params.bot.access_hash === botPeer.access_hash));
    const channelRead = archive?.complete && method === 'messages.search' && params.q === query
      && params.peer?._ === 'inputPeerChannel' && params.limit === 20
      && archive.peers.get(`c:${params.peer.channel_id}`)?.input === params.peer;
    const detailChannel = detailRequest && archive.peers.get(detailRequest.peerKey);
    const detailRead = !direct_only && archive?.complete && method === 'channels.getMessages'
      && detailChannel && isOscarChannel(detailChannel) && params.channel?._ === 'inputChannel'
      && params.channel.channel_id === detailChannel.input.channel_id
      && params.channel.access_hash === detailChannel.input.access_hash && Array.isArray(params.id)
      && params.id.length > 0 && params.id.length <= 20
      && params.id.every(id => id._ === 'inputMessageID' && detailRequest.ids.has(id.id));
    if (!archiveRead && !botRead && !channelRead && !detailRead) throw {type: 'BRIDGE_UNAVAILABLE'};
    const remaining = until - Date.now();
    if (remaining < 250) throw {type: 'BUDGET_EXHAUSTED'};
    let timer;
    try {
      const value = await Promise.race([
        api.invokeApi(method, params, {
          noErrorBox: true, ignoreErrors: true, noRetry: true, rawError: true,
          floodMaxTimeout: 0, stopTime: until
        }),
        new Promise((_, reject) => { timer = setTimeout(() => reject({type: 'BUDGET_EXHAUSTED'}), remaining); })
      ]);
      assertAccount();
      return value;
    } finally { clearTimeout(timer); }
  }
  function peers(response) {
    const entities = new Map();
    for (const user of response.users || []) {
      if (user._ !== 'user') continue;
      entities.set(`u:${user.id}`, {input: user.pFlags?.self ? {_: 'inputPeerSelf'}
        : {_: 'inputPeerUser', user_id: user.id, access_hash: user.access_hash},
      readable: !user.pFlags?.deleted,
      title: [user.first_name, user.last_name].filter(Boolean).join(' '), username: user.username});
    }
    for (const chat of response.chats || []) {
      const readable = !chat.pFlags?.restricted && !chat.pFlags?.kicked && !chat._.endsWith('Forbidden');
      // Unavailable peers still supply the cursor needed to reach later dialogs.
      if (chat._ === 'chat' || chat._ === 'chatForbidden') entities.set(`g:${chat.id}`, {
        input: {_: 'inputPeerChat', chat_id: chat.id}, title: chat.title, readable});
      if (chat._ === 'channel' || chat._ === 'channelForbidden') entities.set(`c:${chat.id}`, {
        input: {_: 'inputPeerChannel', channel_id: chat.id, access_hash: chat.access_hash},
        title: chat.title, username: chat.username,
        usernames: (chat.usernames || []).filter(item => item.pFlags?.active).map(item => item.username),
        publicMessages: true, readable});
    }
    return entities;
  }
  function saveDialogs(response, entities) {
    for (const dialog of response.dialogs || []) {
      // WebK documents that pinned main-folder entries can leak into folder responses.
      if (dialog._ !== 'dialog' || dialog.folder_id !== 1) continue;
      const id = key(dialog.peer), entity = entities.get(id);
      if (id && entity?.readable) archive.peers.set(id, entity);
    }
  }
  function progress() {
    const channels = phase === 'archives' ? [] : [...search.channels.values()];
    return {phase, current: phase === 'archives' ? archive?.peers.size || 0 : search?.seen || 0,
      total: phase === 'archives' ? archive?.total || 0 : search?.total || 0,
      global_pages: globalPages, global_dialogs: globalDialogs.size, direct_links: directLinks,
      direct_dialogs: phase === 'archives' ? 0 : search.directDialogs.size,
      channel_total: channels.length, channel_checked: channels.filter(c => c.checked).length,
      channel_failed: channels.filter(c => c.failed).length, channel_pages: channelPages};
  }
  function richContent(message) {
    if (richCache.has(message)) return richCache.get(message);
    const result = {text: '', links: [], buttons: []};
    let nodes = 0;
    const visit = (node, depth = 0) => {
      if (++nodes > 2000 || depth > 24) return '';
      if (typeof node === 'string') return node.slice(0, 16000);
      if (Array.isArray(node)) return node.slice(0, 2000).map(item => visit(item, depth + 1)).join('\n');
      if (!node || typeof node !== 'object') return '';
      if (node._ === 'textUrl' && typeof node.url === 'string') {
        result.links.push(node.url);
        const label = visit(node.text, depth + 1);
        // Keep share URLs beside their labels for multi-work lists. Other hyperlinks present only their label.
        return /^https?:\/\/pan\.quark\.cn\/s\//i.test(node.url) ? label + ' ' + node.url + ' ' : label;
      }
      if (node._ === 'pageButton') result.buttons.push(node);
      if (node._ === 'textConcat' && Array.isArray(node.texts)) {
        return node.texts.slice(0, 2000).map(item => visit(item, depth + 1)).join('');
      }
      return ['text', 'title', 'caption', 'credit', 'blocks', 'items', 'rows', 'cells', 'cover', 'buttons']
        .filter(field => node[field] !== undefined).map(field => visit(node[field], depth + 1)).filter(Boolean).join('\n');
    };
    if (message.rich_message?._ === 'richMessage') result.text = visit(message.rich_message.blocks).slice(0, 32000);
    richCache.set(message, result);
    return result;
  }
  const messageText = message => {
    const plain = String(message.message || ''), rich = richContent(message).text;
    return rich && /^rich message$/i.test(plain.trim()) ? rich : [plain, rich].filter(Boolean).join('\n');
  };
  const postTime = post => Math.max(0, ...[post.date, post.edit_date].filter(Number.isSafeInteger));
  // Oscar search also matches the synopsis, hashtags and recommendations underneath a different work.
  function headingOf(text, allowTag = false) {
    for (const line of text.split(/\r?\n/)) {
      const heading = line.normalize('NFKC').replace(/[\u200b-\u200f\ufeff]/g, '').trim()
        .replace(/^[^\p{L}\p{N}\[【《#]+/u, '')
        .replace(/^(?:[\[【]\s*(?:[^\p{L}\p{N}]*\s*(?:动漫|动画|剧集|电影|电视剧|国漫|番剧)|\d{4}-\d\d-\d\d)\s*[\]】]\s*)+/u, '')
        .replace(/^(?:资源名称|名称|片名|标题)\s*[:：]\s*/u, '').trim();
      if (heading) return !allowTag && heading.startsWith('#') ? '' : heading.replace(/^[《【#]+/u, '').trim();
    }
    return '';
  }
  const needle = query.normalize('NFKC').trim().toLowerCase().replace(/\s+(?:第?\d+集|\d{2,3})$/u, '');
  const matchesHeading = heading => needle && heading.toLowerCase().startsWith(needle) &&
    /^(?:$|[\s\p{P}\p{S}]|第[\d零一二三四五六七八九十]+[季部集]|全集|更新至|全\d+集|\d+(?:\s*[(（]|$))/u.test(heading.slice(needle.length));
  function headingSeason(heading) {
    const marker = heading.match(/第\s*([\d一二三四五六七八九十]+)\s*[季部]|\b(?:season\s*|s)(\d{1,2})\b/i);
    if (!marker) return null;
    const value = marker[1] || marker[2], digits = '零一二三四五六七八九';
    if (/^\d+$/.test(value)) return Number(value);
    const [ten, unit] = value.split('十');
    return unit === undefined ? digits.indexOf(ten) : (ten ? digits.indexOf(ten) : 1) * 10 + digits.indexOf(unit);
  }
  const buttons = message => [...(message.reply_markup?.rows || []).flatMap(row => row.buttons || []),
    ...richContent(message).buttons]
    .filter(button => button && typeof button === 'object').map(button => {
      const type = ['keyboardInlineButton', 'pageButton'].includes(button._) ? button.type : null;
      if (type?._ === 'inlineButtonTypeUrl') return {_: 'keyboardButtonUrl', text: button.text, url: type.url};
      if (type?._ === 'inlineButtonTypeCopy') return {_: 'keyboardButtonCopy', text: button.text, copy_text: type.copy_text};
      return button;
    });
  function shares(message) {
    const text = messageText(message);
    const links = [text, ...richContent(message).links,
      ...(message.entities || []).filter(e => e._ === 'messageEntityTextUrl').map(e => e.url || ''),
      ...buttons(message).filter(b => b._ === 'keyboardButtonUrl').map(b => b.url || ''),
      ...buttons(message).filter(b => b._ === 'keyboardButtonCopy').map(b => b.copy_text || '')].join('\n');
    const ids = new Set([...links.matchAll(/https?:\/\/pan\.quark\.cn\/s\/([A-Za-z0-9]{6,32})(?![A-Za-z0-9])/g)].map(m => m[1]));
    return [...links.matchAll(/https?:\/\/pan\.quark\.cn\/s\/[A-Za-z0-9]{6,32}(?![A-Za-z0-9])(?:[?#][^\s<>"'，。；、）】]*)?/g)].map(match => {
      const parsed = new URL(match[0]);
      parsed.protocol = 'https:';
      if (!parsed.searchParams.has('pwd') && ids.size === 1) {
        const passcode = /(?:提取码|访问码|密码)\s*[:：]?\s*([A-Za-z0-9]{4})(?![A-Za-z0-9])/i.exec(text);
        if (passcode) parsed.searchParams.set('pwd', passcode[1]);
      }
      return parsed.toString();
    });
  }
  function addShares(message, post, entity, priority = false) {
    const text = messageText(post), urls = [...new Set(shares(message))];
    // A multi-work index must associate each link with its own introduction before truncation.
    const contexts = new Map();
    const locationKey = raw => { const url = new URL(raw); return url.pathname + url.hash; };
    const multiple = new Set(urls.map(locationKey)).size > 1;
    if (multiple) {
      let body = messageText(message);
      for (const e of [...(message.entities || [])].sort((a, b) => b.offset - a.offset)) {
        if (e._ === 'messageEntityTextUrl' && Number.isInteger(e.offset) && Number.isInteger(e.length)
          && body.startsWith(String(message.message || '').slice(0, e.offset + e.length))
          && e.offset >= 0 && e.length > 0 && e.offset + e.length <= String(message.message || '').length) {
          const end = e.offset + e.length;
          body = body.slice(0, end) + ' ' + e.url + body.slice(end);
        }
      }
      const links = [...body.matchAll(/https?:\/\/pan\.quark\.cn\/s\/[A-Za-z0-9]{6,32}(?![A-Za-z0-9])(?:[?#][^\s<>"'，。；、）】]*)?/g)];
      let end = 0;
      for (const link of links) {
        const lines = body.slice(end, link.index).split(/\r?\n/).map(s => s.trim()).filter(Boolean);
        const metadata = lines.findIndex(s => /^(?:#|(?:简介|描述|标签|剧情介绍|相关推荐|同类推荐)\s*[:：])/u.test(s));
        if (metadata >= 0) lines.length = metadata;
        if (/^(?:夸克|链接|連結|地址|下载|下载地址|链接地址|夸克网盘|资源链接)\s*[:：]?$/u.test(lines.at(-1) || '')) lines.pop();
        const intro = lines.at(-1) || '';
        const path = locationKey(link[0]);
        if (!contexts.has(path)) contexts.set(path, intro);
        end = link.index + link[0].length;
      }
    }
    for (const url of urls) {
      const intro = multiple ? contexts.get(locationKey(url)) || '' : text;
      const heading = headingOf(intro), season = headingSeason(heading);
      const matching = matchesHeading(heading) && (target_season === null || season === null || season === target_season);
      if (multiple && !matching) continue;
      const title = priority && !multiple ? headingOf(text) : intro.split('\n').map(s => s.trim()).find(Boolean) || '';
      const content = priority && !multiple ? title.split(/https?:\/\//i)[0] : intro;
      const candidate = {title: title.slice(0,240), url, content: content.slice(0,1600), source_type: 'telegram_web',
        datetime: postTime(post)};
      // Another post can give the same URL its first correct title, season or publication date.
      const evidence = JSON.stringify([key(post.peer_id), post.id, candidate.datetime, url, candidate.title, multiple, content !== intro]);
      if (search.urls.has(evidence)) {
        if (priority) bot.reply_duplicates++;
        continue;
      }
      search.urls.add(evidence);
      if (entity.publicMessages && /^[a-zA-Z][a-zA-Z0-9_]{4,31}$/.test(entity.username || '') && Number.isInteger(post.id) && post.id > 0) {
        candidate.source_url = `https://t.me/${entity.username}/${post.id}`;
      }
      const item = {peerKey: key(post.peer_id), candidate, priority};
      if (priority) {
        search.pending.unshift(item); bot.links++;
        search.botResults.set(evidence, {...item, payload: activeJob.payload});
        if (search.botResults.size > 100) search.botResults.delete(search.botResults.keys().next().value);
      } else {
        // Keep alternate titles for the application's alias matcher, behind title hits.
        const queue = matching ? search.direct : search.other;
        if (!queue.has(item.peerKey)) queue.set(item.peerKey, []);
        queue.get(item.peerKey).push(candidate);
        search.directDialogs.add(item.peerKey);
        if (matching && search.channels.has(item.peerKey)) {
          const channel = search.channels.get(item.peerKey);
          channel.checked = true;
          channel.failed = false;
          channel.offset = null;
        }
        directLinks++;
      }
    }
  }
  function resourcePayload(button) {
    const reject = reason => { bot.button_rejections[reason] = (bot.button_rejections[reason] || 0) + 1; };
    if (button._ !== 'keyboardButtonUrl' || typeof button.url !== 'string') return reject('not_url');
    try {
      // Telegram accepts equivalent deep links; the bot and resource ID authorize the action, not its label.
      let raw = button.url.trim().replace(/^tg:(?:\/\/)?resolve\/?\?/i, 'tg://resolve?');
      if (/^(?:t\.me|telegram\.me|telegram\.dog|oscar4kbot\.t\.me)\//i.test(raw)) raw = 'https://' + raw;
      const url = new URL(raw);
      if (url.username || url.password || url.port) return reject('invalid_url');
      const path = decodeURIComponent(url.pathname).toLowerCase();
      const tg = url.protocol === 'tg:' && url.hostname === 'resolve' && !path
        && url.searchParams.getAll('domain').length === 1 && url.searchParams.get('domain').toLowerCase() === 'oscar4kbot';
      const web = ['http:', 'https:'].includes(url.protocol) && (
        ['t.me', 'telegram.me', 'telegram.dog'].includes(url.hostname) && /^\/oscar4kbot\/?$/.test(path)
        || url.hostname === 'oscar4kbot.t.me' && path === '/');
      if (!tg && !web) return reject('other_target');
      if (url.searchParams.getAll('start').length !== 1 || !tg && url.searchParams.has('domain')
        || ['startgroup', 'startchannel', 'startapp', 'game', 'appname', 'attach', 'choose', 'admin', 'text', 'profile']
          .some(key => url.searchParams.has(key))) return reject('other_action');
      const payload = url.searchParams.get('start');
      if (/^get[0-9]{1,20}$/.exec(payload)?.[0] === payload) return payload;
      return reject('invalid_payload');
    } catch (_) { return reject('invalid_url'); }
  }
  async function resolveResourceButton() {
    if (botChecked || !search.botPending.length || until - Date.now() < 1000) return;
    botChecked = true;
    const item = search.botPending[0], entity = archive.peers.get(item.peerKey);
    if (!entity || !isOscarChannel(entity)) { search.botPending.shift(); return; }
    let job = botJobs.get(item.payload);
    // An already completed lookup can predate an edit that changes this button's download link.
    if (job?.replies && item.post.date > Math.floor(job.created / 1000)) job = null;
    if (!job) {
      while (botJobs.size >= 100) botJobs.delete(botJobs.keys().next().value);
      job = {payload: item.payload, created: Date.now(), polls: 0};
      botJobs.set(item.payload, job);
    }
    activeJob = job;
    try {
      const postSeason = headingSeason(headingOf(messageText(item.post)));
      const replyHeading = m => {
        const rich = headingOf(richContent(m).text, true);
        return matchesHeading(rich) || /\bID\s*[:：#]?\s*\d+\b/i.test(rich) ? rich : headingOf(messageText(m), true);
      };
      const matchesReply = m => {
        const heading = replyHeading(m), season = headingSeason(heading);
        const id = heading.match(/\bID\s*[:：#]?\s*(\d+)\b/i)?.[1];
        const replyTo = m.reply_to?.reply_to_msg_id;
        if ((id && id !== job.payload.slice(3)) || (replyTo && job.requestId && replyTo !== job.requestId)
          || (season !== null && [postSeason, target_season].some(wanted => wanted !== null && wanted !== season))) return false;
        if (matchesHeading(heading)) return true;
        // Replies with no title must identify the exact resource or the corresponding /start message.
        const label = heading.split(/https?:\/\//i, 1)[0].replace(/\bID\s*[:：#]?\s*\d+\b/ig, '').trim();
        return /^(?:资源(?:链接)?|夸克(?:网盘)?|链接)?[\s\p{P}\p{S}]*$/u.test(label) &&
          Boolean(id || (job.requestId && replyTo === job.requestId));
      };
      if (!job.replies && !job.failed) {
        const resolved = await invoke('contacts.resolveUsername', {username: 'Oscar4KBot'});
        const user = (resolved.users || []).find(u => u._ === 'user' && u.id === resolved.peer?.user_id);
        if (!user?.pFlags?.bot || user.pFlags.deleted || user.pFlags.restricted || !user.access_hash
          || user.username?.toLowerCase() !== 'oscar4kbot') throw {type: 'BOT_UNAVAILABLE'};
        botPeer = {_: 'inputPeerUser', user_id: user.id, access_hash: user.access_hash};
        const history = min => invoke('messages.getHistory', {peer: botPeer, offset_id: 0, offset_date: 0,
          add_offset: 0, limit: min === null ? 1 : 10, max_id: 0, min_id: min || 0, hash: '0'});
        if (!job.started) {
          const before = await history(null);
          if (!Array.isArray(before.messages)) throw {type: 'BOT_UNAVAILABLE'};
          job.baseline = Math.max(0, ...before.messages.map(m => Number(m.id) || 0));
          if (until - Date.now() < 500) throw {type: 'BUDGET_EXHAUSTED'};
          const random = crypto.getRandomValues(new Uint32Array(2));
          job.randomId = (BigInt.asIntN(64, (BigInt(random[0]) << 32n) | BigInt(random[1])) || 1n).toString();
          job.started = true; // An ambiguous timeout must not send another /start on the next batch.
          job.waitUntil = Date.now() + 45000;
          bot.requests++;
          let started;
          try {
            started = await invoke('messages.startBot', {bot: {_: 'inputUser', user_id: user.id,
              access_hash: user.access_hash}, peer: botPeer, random_id: job.randomId, start_param: job.payload});
          } catch (error) {
            if (/^FLOOD(?:_PREMIUM)?_WAIT_/.test(String(error?.type || ''))) job.started = false;
            throw error;
          }
          job.requestId = (started.updates || []).map(u => u.message).find(m => m?.pFlags?.out
            && key(m.peer_id) === `u:${user.id}` && m.message === `/start ${job.payload}`)?.id;
        }
        // Poll once per paced search batch; other archived chats must not wait for this bot.
        const response = await history(job.baseline);
        if (!Array.isArray(response.messages)) throw {type: 'BOT_UNAVAILABLE'};
        const fresh = response.messages.filter(m => m._ === 'message' && !m.pFlags?.out
          && m.id > job.baseline && key(m.peer_id) === `u:${user.id}` && (!m.from_id || key(m.from_id) === `u:${user.id}`));
        bot.reply_messages += fresh.length;
        bot.reply_rich += fresh.filter(m => m.rich_message?._ === 'richMessage').length;
        const linked = fresh.filter(m => shares(m).length);
        bot.reply_links += linked.length;
        const replies = linked.filter(matchesReply);
        bot.reply_matched += replies.length;
        if (replies.length) job.replies = replies;
        if (!job.replies && (++job.polls >= 15 || Date.now() >= job.waitUntil)) job.failed = true;
      }
      if (job.replies) {
        for (const reply of job.replies.filter(matchesReply)) addShares(reply, item.post, entity, true);
        search.botPending.shift();
      } else if (job.failed) { bot.failed++; search.botPending.shift(); }
    } catch (error) {
      const type = String(error?.type || '');
      if (/FLOOD|ACCOUNT_CHANGED|AUTH_KEY|SESSION_|BUDGET_EXHAUSTED/.test(type)) throw error;
      job.failed = true; bot.failed++; search.botPending.shift();
    } finally {
      activeJob = null; botPeer = null;
    }
  }
  async function messageDetails(messages, channel) {
    const peerKey = `c:${channel.input.channel_id}`;
    const ids = new Set(messages.filter(message => key(message.peer_id) === peerKey
      && message._ === 'message' && Number.isInteger(message.id) && message.id > 0 && !buttons(message).length)
      .slice(0, 20).map(message => message.id));
    if (!ids.size) return messages;
    detailRequest = {peerKey, ids};
    try {
      // Search previews can omit inline keyboards; read these exact archived posts once in a batch.
      const response = await invoke('channels.getMessages', {
        channel: {_: 'inputChannel', channel_id: channel.input.channel_id, access_hash: channel.input.access_hash},
        id: [...ids].map(id => ({_: 'inputMessageID', id}))});
      if (!Array.isArray(response.messages)) throw {type: 'BRIDGE_UNAVAILABLE'};
      const full = new Map(response.messages.filter(message => key(message.peer_id) === peerKey
        && message._ === 'message' && ids.has(message.id)).map(message => [message.id, message]));
      bot.details_read += full.size;
      bot.details_failed += ids.size - full.size;
      return messages.map(message => full.get(message.id) || message);
    } catch (error) {
      if (/FLOOD|ACCOUNT_CHANGED|AUTH_KEY|SESSION_|BUDGET_EXHAUSTED/.test(String(error?.type || ''))) throw error;
      bot.details_failed += ids.size;
      return messages;
    } finally { detailRequest = null; }
  }
  function collectMessages(messages) {
    for (const message of messages) {
      search.seen++;
      const entity = archive.peers.get(key(message.peer_id));
      if (!entity || message._ !== 'message') continue;
      addShares(message, message, entity);
      if (direct_only || !isOscarChannel(entity)) continue;
      const actions = buttons(message);
      bot.button_count += actions.length;
      const heading = headingOf(messageText(message)), season = headingSeason(heading);
      if (!matchesHeading(heading) || target_season !== null && season !== null && season !== target_season) continue;
      const resources = actions.map(button => ({button, payload: resourcePayload(button)})).filter(item => item.payload);
      const primary = resources.find(({button}) => /^[\s\p{P}\p{S}]*(?:点击)?获取资源/u.test(button.text?.text || button.text)) || resources[0];
      for (const {payload} of resources) {
        const date = postTime(message), previous = search.botSeen.get(payload);
        if (previous !== undefined && previous >= date) continue;
        if (previous !== undefined) search.botPending = search.botPending.filter(item => item.payload !== payload);
        search.botSeen.set(payload, date); bot.buttons++;
        search.botPending.push({payload, season, primary: payload === primary.payload,
          post: {id: message.id, peer_id: message.peer_id, date, message: messageText(message)}, peerKey: key(message.peer_id)});
      }
    }
  }
  async function readChannel(cursor, oscar) {
    const channel = archive.peers.get(cursor.id);
    try {
      if (!channel.input.access_hash) throw {type: 'CHANNEL_UNAVAILABLE'};
      const response = await invoke('messages.search', {peer: channel.input, q: query,
        filter: {_: 'inputMessagesFilterEmpty'}, min_date: 0, max_date: 0, offset_id: cursor.offset,
        add_offset: 0, limit: 20, max_id: 0, min_id: 0, hash: '0'});
      if (!Array.isArray(response.messages)) throw {type: 'BRIDGE_UNAVAILABLE'};
      const posts = response.messages.filter(m => key(m.peer_id) === cursor.id);
      if (oscar) {
        bot.channel_posts = posts.length;
        collectMessages(await messageDetails(posts, channel));
      } else {
        channelPages++;
        cursor.checked = true;
        collectMessages(posts);
        if (cursor.offset === null) return; // A matching direct share was found.
      }
      cursor.read += posts.length;
      const more = response._ !== 'messages.messages' && posts.length > 0 &&
        (Number.isInteger(response.count) ? cursor.read < response.count : posts.length >= 20);
      const next = posts.at(-1)?.id;
      if (more && !(Number.isInteger(next) && next > 0 && (!cursor.offset || next < cursor.offset))) {
        throw {type: 'PAGINATION_FAILED'};
      }
      cursor.offset = more ? next : null;
    } catch (error) {
      if (/FLOOD|ACCOUNT_CHANGED|AUTH_KEY|SESSION_|BUDGET_EXHAUSTED/.test(String(error?.type || ''))) throw error;
      if (oscar) bot.failed++;
      else { cursor.checked = true; cursor.failed = true; }
      cursor.offset = null;
    }
  }
  function drain() {
    // Alternate bot replies and direct shares, even when the caller can take only one result.
    while (results.length < limit) {
      const queue = search.direct.size ? search.direct : search.other;
      if (search.pending.length && (!queue.size || !search.preferDirect)) {
        const item = search.pending.shift(), entity = archive.peers.get(item.peerKey);
        if (!entity || !isOscarChannel(entity)) continue;
        results.push(item.candidate);
        search.preferDirect = true;
      } else if (queue.size) {
        // Move a busy dialog to the back after each result, across pages and batches.
        const [peerKey, candidates] = queue.entries().next().value;
        queue.delete(peerKey);
        if (!archive.peers.has(peerKey)) continue;
        if (queue.size && peerKey === search.lastDirect) {
          queue.set(peerKey, candidates);
          continue;
        }
        results.push(candidates.shift());
        if (candidates.length) queue.set(peerKey, candidates);
        search.lastDirect = peerKey;
        search.preferDirect = false;
      } else break;
    }
  }
  try {
    // Refresh the complete archive membership for every request. A timed-out
    // archive listing resumes from its cursor; it is never treated as the whole folder.
    if (!archive || archive.complete) {
      archive = state.archives = {peers: new Map(), pinned: false, complete: false,
        date: 0, id: 0, peer: empty(), total: 0, cursor: ''};
    }
    if (!archive.pinned) {
      const response = await invoke('messages.getPinnedDialogs', {folder_id: 1});
      if (!Array.isArray(response.dialogs)) throw {type: 'BRIDGE_UNAVAILABLE'};
      saveDialogs(response, peers(response));
      archive.pinned = true;
    }
    while (!archive.complete) {
      const response = await invoke('messages.getDialogs', {folder_id: 1, exclude_pinned: true,
        offset_date: archive.date, offset_id: archive.id, offset_peer: archive.peer, limit: 100, hash: '0'});
      if (!Array.isArray(response.dialogs) || !Array.isArray(response.messages)) throw {type: 'BRIDGE_UNAVAILABLE'};
      const entities = peers(response);
      saveDialogs(response, entities);
      archive.total = Math.max(archive.total, Number(response.count) || archive.peers.size);
      if (response._ === 'messages.dialogs' || !response.dialogs.length) { archive.complete = true; break; }
      const last = response.dialogs[response.dialogs.length - 1];
      const id = key(last.peer), entity = entities.get(id);
      const message = response.messages.find(m => key(m.peer_id) === id && m.id === last.top_message);
      const cursor = `${id}/${last.top_message}/${message?.date}`;
      if (!entity || !message?.date || cursor === archive.cursor) throw {type: 'PAGINATION_FAILED'};
      archive.cursor = cursor; archive.date = message.date; archive.id = last.top_message; archive.peer = entity.input;
    }
    phase = 'search';
    if (!search || search.refreshRequested) {
      if (!search && searches.size >= 20) searches.delete(searches.keys().next().value);
      // Reread new posts on refresh, carrying unfinished buttons and links they already resolved.
      const botResults = search?.botResults || new Map();
      const botPending = search?.botPending || [];
      search = {query, id: 0, peer: empty(), rate: 0, cursor: '', seen: 0, total: 0,
        done: false, exhausted: false, pending: [...botResults.values()], urls: new Set(botResults.keys()),
        channels: new Map(), lastChannel: search?.lastChannel, directDialogs: new Set(),
        direct: new Map(), other: new Map(), preferDirect: botResults.size > 0,
        botPending, botSeen: new Map(), botResults, used: Date.now()};
      for (const item of [...botResults.values(), ...botPending]) {
        search.botSeen.set(item.payload, Math.max(search.botSeen.get(item.payload) || 0, item.post?.date ?? item.candidate.datetime));
      }
      searches.set(searchKey, search);
    }
    const oscar = [...archive.peers].find(([, entity]) => isOscarChannel(entity));
    bot.channel_archived = oscar ? 1 : 0;
    const channelKey = direct_only ? undefined : oscar?.[0];
    if (search.oscar?.id !== channelKey) search.oscar = channelKey ? {id: channelKey, offset: 0, read: 0} : null;
    // Membership and access_hash come from this request's complete archive listing, never from a search result.
    search.channels = new Map([...archive.peers]
      .filter(([, entity]) => entity.input._ === 'inputPeerChannel' && !isOscarChannel(entity))
      .map(([id]) => [id, search.channels.get(id) || {id, offset: 0, read: 0}]));
    for (const collection of [search.directDialogs, search.direct, search.other]) {
      for (const id of collection.keys()) if (!archive.peers.has(id)) collection.delete(id);
    }
    search.botPending = search.botPending.filter(({peerKey}) => {
      const current = archive.peers.get(peerKey);
      return current && isOscarChannel(current);
    });
    // Always advance the archived global cursor, even when a previous page or bot has a full queue.
    // Bound the lookahead so a deep search cannot consume the whole budget before ordinary channels.
    while (!search.exhausted && !search.stalled && archive.peers.size && globalPages < 2 && (!globalPages || directLinks < limit)) {
      const response = await invoke('messages.searchGlobal', {folder_id: 1, q: query,
        filter: {_: 'inputMessagesFilterEmpty'}, min_date: 0, max_date: 0,
        offset_rate: search.rate, offset_peer: search.peer, offset_id: search.id, limit: 100});
      if (!Array.isArray(response.messages)) throw {type: 'BRIDGE_UNAVAILABLE'};
      const entities = peers(response);
      globalPages++;
      for (const message of response.messages) {
        if (archive.peers.has(key(message.peer_id))) globalDialogs.add(key(message.peer_id));
      }
      search.total = Math.max(search.total, Number(response.count) || response.messages.length);
      collectMessages(response.messages);
      if (response._ === 'messages.messages' || !response.messages.length) { search.exhausted = true; break; }
      const last = response.messages[response.messages.length - 1];
      const id = key(last.peer_id), entity = entities.get(id) || archive.peers.get(id);
      const nextRate = response.next_rate ?? last.date ?? 0;
      const cursor = `${id}/${last.id}/${nextRate}`;
      if (!entity || !last.id || cursor === search.cursor) {
        // A bad global cursor must not hide valid links or prevent the independent channel pass.
        search.stalled = true;
        break;
      }
      search.cursor = cursor; search.id = last.id; search.peer = entity.input; search.rate = nextRate;
    }
    // Probe channels with missing direct title hits in rotation. Refresh restarts global pagination,
    // but does not force the same first channels to consume every subsequent run's allowance.
    const channels = [...search.channels.values()];
    const start = channels.findIndex(c => c.id === search.lastChannel) + 1;
    const remaining = channels.slice(start).concat(channels.slice(0, start)).filter(c => c.offset !== null);
    remaining.sort((a, b) => Number(!!a.checked) - Number(!!b.checked));
    for (const cursor of remaining.slice(0, 3)) {
      if (until - Date.now() < 1000) break;
      search.lastChannel = cursor.id;
      await readChannel(cursor, false);
    }
    if (channelKey && search.oscar.offset !== null) await readChannel(search.oscar, true);
    // Finish a started request first. Then try the main button on matching-season posts, newest first.
    const botRank = item => {
      const job = botJobs.get(item.payload);
      if (job?.started && !job.replies && !job.failed) return 4;
      return Number(target_season !== null && item.season === target_season) * 2 + Number(item.primary);
    };
    search.botPending.sort((a, b) => botRank(b) - botRank(a) || b.post.date - a.post.date);
    if (!direct_only) await resolveResourceButton();
    drain();
    if (!archive.peers.size) search.exhausted = true;
    bot.pending = search.botPending.length;
    const drained = (!channelKey || search.oscar.offset === null)
      && channels.every(c => c.offset === null) && !search.direct.size && !search.other.size
      && !search.pending.length && !bot.pending;
    if (drained && search.stalled) {
      search.stalled = false;
      throw {type: 'PAGINATION_FAILED'};
    }
    search.done = search.exhausted && drained;
    if (search.done) phase = 'complete';
    return {success: true, results, archived_count: archive.peers.size,
      partial: !search.done, progress: progress(), bot};
  } catch (error) {
    const type = String(error?.type || error?.message || '');
    if (search && archive?.complete && /FLOOD|BUDGET_EXHAUSTED/.test(type)) drain();
    const flood = /FLOOD(?:_PREMIUM)?_WAIT_(\d+)/.exec(type);
    let code = flood ? 'FLOOD_WAIT' : ['ACCOUNT_CHANGED','AUTH_KEY_UNREGISTERED','SESSION_REVOKED','SESSION_EXPIRED'].includes(type)
      ? 'AUTH_REQUIRED' : ['BUDGET_EXHAUSTED','PAGINATION_FAILED','BRIDGE_UNAVAILABLE'].includes(type) ? type : 'SEARCH_FAILED';
    return {success: code === 'BUDGET_EXHAUSTED', code, results,
      partial: true, archived_count: archive?.peers.size || 0, progress: progress(),
      bot: {...bot, pending: search?.botPending.length || 0},
      retry_after: flood ? Math.min(86400, Number(flood[1])) : 0};
  }
}
