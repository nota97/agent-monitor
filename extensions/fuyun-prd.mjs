import { mkdtempSync, writeFileSync, chmodSync, mkdirSync, readFileSync, realpathSync, renameSync, constants } from 'node:fs';
import { open } from 'node:fs/promises';
import { tmpdir, homedir } from 'node:os';
import { join, resolve, relative, sep } from 'node:path';
import { randomUUID } from 'node:crypto';

// 业务运行时与日志列表只读查询，排除其他管理、任意 SQL、业务执行与无分页列表。
const READ_APIS = new Map([
  ['/api/eform/engine/viewEngine/queryViewListPage', 'POST'],
  ['/api/eform/engine/viewEngine/querySubTableListPage', 'POST'],
  ['/api/eform/engine/formEngine/getData', 'GET'],
  ['/api/eform/engine/formEngine/getDataById', 'GET'],
  ['/api/eform/engine/boEngine/getData', 'GET'],
  ['/api/system/log/operationlog/list', 'GET'],
  ['/api/system/dataLog/list', 'GET'],
]);
const MAX_BYTES = 1024 * 1024;
const SECRET_KEY = /token|authorization|password|passwd|secret|cookie|api[_-]?key/i;
const PAGE_SIZE = /^(?:pageSize|size|limit)$/i;

export function normalizePrdBase(raw) {
  const url = new URL(raw.trim());
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.search || url.hash || /(?:^|\/)api(?:\/|$)/i.test(decodeURIComponent(url.pathname))) {
    throw new Error('请输入不含账号、查询参数和页面路由的 http/https 部署根地址，可保留子路径');
  }
  return url.href.replace(/\/+$/, '');
}

// 仅在 /prd-connect 命令内部识别请求参数。
export function isPrdRequestInput(text) {
  return /\bcurl\b/i.test(text) && /x-access-token|authorization\s*:/i.test(text);
}

// 仅解析浏览器 Copy as cURL (bash) 的字面量；不展开变量、不执行命令。
function curlWords(text) {
  const words = [];
  let word = '', quote = '', started = false;
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (quote === "'") {
      if (c === "'") quote = '';
      else word += c;
    } else if (c === '\\' && quote !== "'") {
      const next = text[++i];
      if (next === undefined) throw new Error('curl-escape');
      if (next === '\n') continue;
      if (next === '\r' && text[i + 1] === '\n') { i++; continue; }
      if (quote === 'ansi') {
        const escapes = { n: '\n', r: '\r', t: '\t', '\\': '\\', "'": "'", '"': '"' };
        if (!(next in escapes)) throw new Error('curl-ansi-escape');
        word += escapes[next];
      } else if (quote === '"' && !['"', '\\', '$', '`'].includes(next)) word += '\\' + next;
      else word += next;
      started = true;
    } else if (quote === 'ansi') {
      if (c === "'") quote = '';
      else word += c;
    } else if (quote === '"') {
      if (c === '"') quote = '';
      else if (c === '$' || c === '`') throw new Error('curl-expansion');
      else word += c;
    } else if (c === '$' && text[i + 1] === "'") {
      quote = 'ansi'; started = true; i++;
    } else if (c === "'" || c === '"') {
      quote = c; started = true;
    } else if (/\s/.test(c)) {
      if (started) words.push(word);
      word = ''; started = false;
    } else {
      if (/[;$`|&<>]/.test(c)) throw new Error('curl-shell-syntax');
      word += c; started = true;
    }
  }
  if (quote) throw new Error('curl-quote');
  if (started) words.push(word);
  return words;
}

export function parsePrdCurl(raw) {
  if (Buffer.byteLength(raw) > 128 * 1024) throw new Error('curl-too-large');
  const text = raw.trim().replace(/^\/prd-connect\s+/, '').replace(/^```(?:bash|sh|shell)?\s*\n([\s\S]*?)\n```$/, '$1');
  const words = curlWords(text);
  if (words.shift() !== 'curl') throw new Error('curl-required');
  let address, method, body;
  const headers = new Map();
  for (let i = 0; i < words.length; i++) {
    const word = words[i];
    if (word === '--compressed') continue;
    if (['-H', '--header', '-X', '--request', '--data-raw', '--data-binary', '--data', '-d', '-b', '--cookie', '--url'].includes(word)) {
      const value = words[++i];
      if (value === undefined) throw new Error('curl-option-value');
      if (word === '-H' || word === '--header') {
        const colon = value.indexOf(':');
        if (colon < 1) throw new Error('curl-header');
        const name = value.slice(0, colon).toLowerCase();
        if (headers.has(name)) throw new Error('curl-duplicate-header');
        headers.set(name, value.slice(colon + 1).trim());
      } else if (word === '-X' || word === '--request') {
        if (method) throw new Error('curl-duplicate-method');
        method = value;
      } else if (word === '-b' || word === '--cookie') {
        // Cookie 不参与连接，也不传给模型。
      } else if (word === '--url') {
        if (address) throw new Error('curl-multiple-urls');
        address = value;
      } else {
        if (body !== undefined || (word === '--data-binary' && value.startsWith('@'))) throw new Error('curl-body');
        body = value;
      }
    } else if (/^https?:\/\//.test(word) && !address) address = word;
    else throw new Error('curl-unsupported-option');
  }
  const url = new URL(address);
  const api = url.pathname.indexOf('/api/');
  if (api < 0 || url.username || url.password || url.hash) throw new Error('curl-url');
  const base = normalizePrdBase(url.origin + url.pathname.slice(0, api));
  const token = (headers.get('x-access-token') || headers.get('authorization')?.replace(/^Bearer\s+/i, '') || '').trim();
  if (!token || /\s|[\x00-\x1f\x7f]/.test(token)) throw new Error('curl-token');
  if (headers.has('x-access-token') && headers.has('authorization')) throw new Error('curl-ambiguous-token');
  const params = { endpoint: url.pathname.slice(api) + url.search, method: method || (body === undefined ? 'GET' : 'POST') };
  if (body !== undefined) {
    try { params.query_payload = JSON.parse(body); }
    catch { throw new Error('curl-json'); }
  }
  if (headers.has('lang')) params.lang = headers.get('lang');
  if (headers.has('seclang')) params.sec_lang = headers.get('seclang');
  if (headers.has('x-server-select')) params.server_select = headers.get('x-server-select');
  if (headers.has('referer')) {
    const page = new URL(headers.get('referer'));
    const prefix = url.pathname.slice(0, api);
    if (page.origin !== url.origin || (prefix && page.pathname !== prefix && !page.pathname.startsWith(prefix + '/'))) throw new Error('curl-referer');
    params.page_path = (page.pathname.slice(prefix.length) || '/') + page.search;
  }
  // 在建立连接前校验只读白名单、分页与参数；原始请求和未使用的头不再传播。
  preparePrdRequest(base, params);
  return { base, token, params };
}

// 路径与描述分开解析；文件内容只交给 cURL 解析器，不发送给模型或执行 Shell。
async function parsePrdConnect(args, cwd) {
  if (/^(?:curl(?:\s|$)|```)/.test(args.trim())) return { ...parsePrdCurl(args), task: '' };
  const match = args.trim().match(/^(?:"([^"]+)"|'([^']+)'|((?:\\[^\r\n]|[^\s\\"'])+))(?=\s|$)([\s\S]*)$/);
  if (!match) throw new Error('curl-file-path');
  let path = match[1] ?? match[2] ?? match[3].replace(/\\(.)/g, '$1');
  if (path.startsWith('~/')) path = join(homedir(), path.slice(2));
  let file;
  let text;
  try {
    file = await open(resolve(cwd, path), constants.O_RDONLY | constants.O_NONBLOCK);
    const stat = await file.stat();
    if (!stat.isFile()) throw new Error('curl-file-type');
    if (stat.size > 128 * 1024) throw new Error('curl-too-large');
    const buffer = Buffer.alloc(128 * 1024 + 1);
    let size = 0;
    while (size < buffer.length) {
      const { bytesRead } = await file.read(buffer, size, buffer.length - size, null);
      if (!bytesRead) break;
      size += bytesRead;
    }
    if (size > 128 * 1024) throw new Error('curl-too-large');
    text = buffer.toString('utf8', 0, size);
  } catch (error) {
    if (['curl-file-type', 'curl-too-large'].includes(error?.message)) throw error;
    throw new Error('curl-file-read');
  } finally { await file?.close(); }
  return { ...parsePrdCurl(text), task: match[4].trim() };
}

function checkPageSize(key, value) {
  if (PAGE_SIZE.test(key) && (!/^\d+$/.test(String(value)) || Number(value) < 1 || Number(value) > 100)) {
    throw new Error('每页数量只能为 1–100，不能使用全量查询');
  }
  if (/^pageNo$/i.test(key) && (!/^\d+$/.test(String(value)) || !Number.isSafeInteger(Number(value)) || Number(value) < 1)) {
    throw new Error('pageNo 必须为正整数，0 会触发部分接口全量读取');
  }
}

function checkBody(value) {
  if (!value || typeof value !== 'object') return;
  for (const [key, item] of Object.entries(value)) {
    if (SECRET_KEY.test(key)) throw new Error('查询参数中不能包含凭证');
    checkPageSize(key, item);
    checkBody(item);
  }
}

export function preparePrdRequest(base, params) {
  const endpoint = params.endpoint;
  if (typeof endpoint !== 'string' || !/^\/api\/[A-Za-z0-9/]+(?:\?[^#\\\s]*)?$/.test(endpoint)) {
    throw new Error('endpoint 必须为 /api/ 开头的原始接口路径，可携带查询参数');
  }
  const parsed = new URL(endpoint, 'https://prd.invalid');
  const method = params.method || (params.query_payload === undefined ? 'GET' : 'POST');
  if (READ_APIS.get(parsed.pathname) !== method) throw new Error('该接口或请求方法不在生产业务只读白名单内');
  for (const [key, value] of parsed.searchParams) {
    if (SECRET_KEY.test(key)) throw new Error('查询参数中不能包含凭证');
    checkPageSize(key, value);
  }
  if (method === 'GET' && params.query_payload !== undefined) throw new Error('GET 不接受请求体');
  if (method === 'POST' && (!params.query_payload || typeof params.query_payload !== 'object' || Array.isArray(params.query_payload))) {
    throw new Error('POST 查询需要对象形式的 query_payload');
  }
  checkBody(params.query_payload);
  if (parsed.pathname.endsWith('ListPage') || parsed.pathname.endsWith('/list')) {
    if (!parsed.searchParams.has('pageSize')) parsed.searchParams.set('pageSize', '20');
    if (!parsed.searchParams.has('pageNo')) parsed.searchParams.set('pageNo', '1');
  }
  if (!parsed.searchParams.has('lang')) parsed.searchParams.set('lang', params.lang || 'zh_CN');
  const headers = { 'Content-Type': 'application/json' };
  if (params.sec_lang !== undefined) {
    if (!/^[a-zA-Z_]{1,16}$/.test(params.sec_lang)) throw new Error('sec_lang 格式无效');
    headers.secLang = params.sec_lang;
  }
  if (params.page_path !== undefined) {
    if (!/^\/(?!\/)/.test(params.page_path) || /[#\\\x00-\x20\x7f]/.test(params.page_path)) throw new Error('page_path 必须为部署根下的 HTTP 页面路径，不含 # 路由片段');
    const page = new URL(`${base}${params.page_path}`);
    for (const key of page.searchParams.keys()) if (SECRET_KEY.test(key)) throw new Error('页面路径不能包含凭证');
    headers.Referer = page.href;
  }
  if (params.server_select !== undefined) {
    if (params.server_select !== 'declare') throw new Error('server_select 仅支持 declare');
    headers['X-Server-Select'] = 'declare';
  }
  const body = params.query_payload === undefined ? undefined : JSON.stringify(params.query_payload);
  if (Buffer.byteLength(body || '') + Buffer.byteLength(endpoint) > 64 * 1024) throw new Error('查询条件过大，请缩小范围');
  return { url: `${base}${parsed.pathname}${parsed.search}`, endpoint: `${parsed.pathname}${parsed.search}`, method, headers, body };
}

export function redactPrd(value, token) {
  if (typeof value === 'string') {
    const text = token ? value.split(token).join('[REDACTED]') : value;
    if (/^\s*[\[{]/.test(text)) {
      try {
        const parsed = JSON.parse(text);
        const clean = redactPrd(parsed, token);
        if (JSON.stringify(clean) !== JSON.stringify(parsed)) return JSON.stringify(clean);
      } catch { /* 非JSON的普通日志继续按凭证模式脱敏。 */ }
    }
    return text.replace(/\bBearer\s+[A-Za-z0-9._~+\/-]+/gi, 'Bearer [REDACTED]')
      .replace(/\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b/g, '[REDACTED]')
      .replace(/((?:x-access-token|authorization|password|passwd|secret|cookie|api[_-]?key|token)["']?\s*[=:]\s*)(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;<>]+)/gi, '$1[REDACTED]');
  }
  if (Array.isArray(value)) return value.map(item => redactPrd(item, token));
  if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).map(([key, item]) => [
    redactPrd(key, token), SECRET_KEY.test(key) ? '[REDACTED]' : redactPrd(item, token),
  ]));
  return value;
}

async function boundedJson(response) {
  if (Number(response.headers.get('content-length')) > MAX_BYTES) {
    await response.body?.cancel();
    throw new Error('response-too-large');
  }
  const reader = response.body?.getReader();
  if (!reader) throw new Error('empty-response');
  const chunks = [];
  let size = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > MAX_BYTES) throw new Error('response-too-large');
      chunks.push(Buffer.from(value));
    }
  } finally { await reader.cancel(); }
  return JSON.parse(Buffer.concat(chunks).toString('utf8'));
}

// macOS的/tmp、/var是系统目录别名，其他符号链接不作为证据路径接受。
const physicalPath = path => path.replace(/^\/(?:tmp|var)(?=\/|$)/, root => realpathSync(root));

// 本地证据操作只处理JSON，不执行日志/SQL，也不向实例发送任何请求。
async function importPrdEvidence(path, cwd, token) {
  if (typeof path !== 'string') throw new Error('请提供用户指定的脱敏 JSON 证据路径');
  const target = resolve(cwd, path);
  if (!target.endsWith('.json') || /(?:^|[/\\])(?:_local|\.pi|\.ssh|凭证[^/\\]*|auth\.json|models\.json)(?:[/\\]|$)/i.test(target)) throw new Error('只允许导入脱敏证据 JSON，不能读取凭证或配置目录');
  let file, value;
  try {
    if (realpathSync(target) !== physicalPath(target)) throw new Error('不允许符号链接');
    file = await open(target, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    const stat = await file.stat();
    if (!stat.isFile() || stat.size > MAX_BYTES) throw new Error('证据须为不超过 1 MiB 的普通 JSON 文件');
    const bytes = Buffer.alloc(MAX_BYTES + 1);
    let length = 0;
    while (length < bytes.length) {
      const { bytesRead } = await file.read(bytes, length, bytes.length - length, null);
      if (!bytesRead) break;
      length += bytesRead;
    }
    if (length > MAX_BYTES) throw new Error('证据超过 1 MiB');
    value = JSON.parse(bytes.toString('utf8', 0, length));
  } catch { throw new Error('无法导入：须为无符号链接、不超过 1 MiB 的有效普通 JSON 文件'); }
  finally { await file?.close(); }
  if (!['operation_history', 'deployment_version', 'business_snapshot'].includes(value?.kind) || typeof value.source !== 'string' || !value.source.trim() ||
    typeof value.captured_at !== 'string' || !Number.isFinite(Date.parse(value.captured_at)) || !Array.isArray(value.records) || value.records.length > 1000 ||
    value.records.some(row => !row || typeof row !== 'object' || Array.isArray(row))) throw new Error('证据格式需要 kind、source、captured_at、records（最多1000条对象）');
  if (value.kind === 'business_snapshot' && typeof value.complete !== 'boolean') throw new Error('离线业务快照必须明确声明 complete');
  return redactPrd({ kind: value.kind, source: value.source, captured_at: value.captured_at, complete: value.complete, records: value.records,
    provenance: '用户提供的离线证据；来源和线上版本未由本工具认证，不作为线上实时查询结果' }, token);
}

function exportPrdEvidence(state, outputPath) {
  if (typeof outputPath !== 'string' || !state.directory) throw new Error('请提供导出目录，且当前会话须已有证据');
  const target = resolve(state.cwd, outputPath);
  const within = relative(state.cwd, target);
  if (!within || within.startsWith('..' + sep) || within === '..' || within.startsWith(sep) || !within.split(sep).includes('evidence') ||
    within.split(sep).some(part => ['_local', '.git', '.pi', '.ssh'].includes(part))) throw new Error('导出须位于当前项目 evidence/ 或工作包 evidence/ 下的新目录');
  // 每层核对真实路径；不跟随既有目录符号链接，不覆盖已有导出。
  let parent = state.cwd;
  for (const part of within.split(sep).slice(0, -1)) {
    parent = join(parent, part);
    try { mkdirSync(parent, { mode: 0o700 }); } catch (error) { if (error.code !== 'EEXIST') throw error; }
    if (realpathSync(parent) !== physicalPath(parent)) throw new Error('导出路径不允许符号链接');
  }
  mkdirSync(target, { mode: 0o700 });
  for (const entry of state.entries) writeFileSync(join(target, entry.file), readFileSync(join(state.directory, entry.file)), { mode: 0o600, flag: 'wx' });
  writeFileSync(join(target, 'index.json'), JSON.stringify({ version: 1, entries: state.entries }, null, 2) + '\n', { mode: 0o600, flag: 'wx' });
  return { directory: target, count: state.entries.length, note: '已导出脱敏副本；未覆盖已有文件，未发送线上请求' };
}

function atPath(value, path) {
  if (typeof path !== 'string' || !path || path.split('.').some(key => ['__proto__', 'prototype', 'constructor'].includes(key))) throw new Error('字段路径无效');
  for (const key of path.split('.')) {
    if (!value || typeof value !== 'object' || !Object.hasOwn(value, key)) return { state: 'missing' };
    value = value[key];
  }
  return { state: value === null ? 'null' : value === '' ? 'empty' : 'value', value };
}

function comparisonRows(evidence, path) {
  if (evidence.truncated || evidence.complete === false || (evidence.status && evidence.status !== 'ok')) throw new Error('不能使用失败、截断或未完整采集的证据做确定对照');
  const selected = atPath(evidence, path || (evidence.response ? 'response.result.records' : 'records'));
  if (!Array.isArray(selected.value) || selected.value.length > 1000) throw new Error('对照路径须指向最多1000条的完整记录数组');
  if (evidence.response && (!Number.isSafeInteger(evidence.response.result?.total) || evidence.response.result.total !== selected.value.length)) throw new Error('单页证据不是完整快照；请先完成有界分页采集');
  return selected.value;
}

function comparePrdEvidence(left, right, params) {
  const { keys, fields } = params;
  if (!Array.isArray(keys) || keys.length < 1 || keys.length > 5 || !Array.isArray(fields) || fields.length < 1 || fields.length > 20 ||
    [...keys, ...fields].some(pair => !pair || typeof pair.left !== 'string' || typeof pair.right !== 'string')) throw new Error('请显式提供1–5组稳定键和1–20组对照字段（left/right映射）');
  const indexed = (evidence, side) => {
    const rows = comparisonRows(evidence, params[`${side}_path`]);
    const groups = new Map(), invalid = [];
    rows.forEach((row, index) => {
      const values = keys.map(pair => atPath(row, pair[side]));
      if (values.some(item => item.state !== 'value' || !['string', 'number', 'boolean'].includes(typeof item.value))) { invalid.push(index); return; }
      const key = JSON.stringify(values.map(item => item.value));
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push({ row, index });
    });
    return { rows, groups, invalid };
  };
  const a = indexed(left, 'left'), b = indexed(right, 'right');
  const comparison = [], ambiguous = [];
  let same = 0, changed = 0, leftOnly = 0, rightOnly = 0;
  for (const key of new Set([...a.groups.keys(), ...b.groups.keys()])) {
    const l = a.groups.get(key) || [], r = b.groups.get(key) || [];
    if (l.length > 1 || r.length > 1) { ambiguous.push({ key: JSON.parse(key), left_rows: l.map(item => item.index), right_rows: r.map(item => item.index) }); continue; }
    if (!l.length || !r.length) {
      if (!r.length) leftOnly++; else rightOnly++;
      comparison.push({ key: JSON.parse(key), outcome: !r.length ? 'left_only' : 'right_only' });
      continue;
    }
    const values = fields.map(pair => ({ field: pair, left: atPath(l[0].row, pair.left), right: atPath(r[0].row, pair.right) }));
    const differences = values.filter(pair => JSON.stringify(pair.left) !== JSON.stringify(pair.right));
    if (differences.length) changed++; else same++;
    comparison.push({ key: JSON.parse(key), outcome: differences.length ? 'changed' : 'same', differences });
  }
  return { status: ambiguous.length || a.invalid.length || b.invalid.length ? 'ambiguous' : 'ok', captured_at: new Date().toISOString(),
    left_id: params.left_id, right_id: params.right_id, left_source: left.provenance || left.instance, right_source: right.provenance || right.instance,
    summary: { left_rows: a.rows.length, right_rows: b.rows.length, same, changed, left_only: leftOnly, right_only: rightOnly },
    invalid_left_rows: a.invalid, invalid_right_rows: b.invalid, ambiguous_keys: ambiguous, comparison,
    note: '按显式稳定键精确对照，类型不同不合并；缺键/null/空字符串分开报告。记录变化不证明变化原因' };
}

const REQUEST_KEYS = ['endpoint', 'method', 'query_payload', 'server_select', 'lang', 'sec_lang', 'page_path'];
const CONTEXT_KEYS = ['server_select', 'lang', 'sec_lang', 'page_path'];
const clone = value => JSON.parse(JSON.stringify(value));
const pickRequest = value => Object.fromEntries(REQUEST_KEYS.filter(key => value[key] !== undefined).map(key => [key, clone(value[key])]));
const sameScope = (scope, owner) => scope?.cwd === resolve(owner.cwd) && scope.session === owner.session;

function requestIdentity(params) {
  const url = new URL(params.endpoint, 'https://prd.invalid');
  return JSON.stringify([url.pathname, ...['viewCode', 'formCode', 'formKey', 'objCode', 'viewDragLayoutCode'].map(key => url.searchParams.getAll(key))]);
}

function requestDiff(before, after, path = '') {
  if (JSON.stringify(before) === JSON.stringify(after)) return [];
  if (before && after && typeof before === 'object' && typeof after === 'object' && !Array.isArray(before) && !Array.isArray(after)) {
    return [...new Set([...Object.keys(before), ...Object.keys(after)])].flatMap(key => requestDiff(before[key], after[key], path ? `${path}.${key}` : key));
  }
  return [{ path, before: before === undefined ? { missing: true } : before, after: after === undefined ? { missing: true } : after }];
}

function previewEvidence(evidence, metadata = {}) {
  const text = JSON.stringify(evidence);
  if (Buffer.byteLength(text) <= 16000) return { ...evidence, truncated: false, ...metadata };
  const keys = ['query_id', 'instance', 'queried_at', 'captured_at', 'http_status', 'business_code', 'error_kind', 'status', 'duration_ms',
    'complete', 'reason', 'total', 'collected', 'max_pages', 'max_rows', 'left_id', 'right_id', 'summary', 'note'];
  const summary = Object.fromEntries(keys.filter(key => evidence[key] !== undefined).map(key => [key, evidence[key]]));
  return { ...summary, context_warnings: evidence.context_warnings,
    request_diff_paths: evidence.request_diff?.slice(0, 40).map(change => change.path.slice(0, 256)),
    response_preview: Buffer.from(text).subarray(0, 12000).toString('utf8'), truncated: true, ...metadata };
}

function queryError(error, signal) {
  if (signal.aborted) return signal.reason?.name === 'TimeoutError' ? 'timeout' : 'cancelled';
  if (error?.name === 'TimeoutError') return 'timeout';
  if (error?.name === 'AbortError') return 'cancelled';
  if (error?.message === 'redirect') return 'redirect';
  if (error?.message === 'response-too-large') return 'response_too_large';
  if (error instanceof SyntaxError || error?.message === 'empty-response') return 'invalid_json';
  return 'network';
}

export function createPrdConnection(fetcher = fetch) {
  let connection, scope;
  const disconnect = () => {
    connection?.controller.abort();
    connection = undefined;
  };
  const scoped = owner => {
    if (!sameScope(scope, owner)) {
      disconnect();
      scope = { cwd: resolve(owner.cwd), session: owner.session, entries: [], templates: new Map() };
    }
    return scope;
  };
  const current = owner => { scoped(owner); return connection; };
  const directory = state => {
    if (!state.directory) {
      state.directory = mkdtempSync(join(tmpdir(), 'pi-fuyun-prd-'));
      chmodSync(state.directory, 0o700);
    }
    return state.directory;
  };
  const save = (state, kind, value) => {
    const id = randomUUID();
    const file = `${id}.json`;
    const path = join(directory(state), file);
    writeFileSync(path, JSON.stringify(value, null, 2) + '\n', { mode: 0o600, flag: 'wx' });
    state.entries.push({ id, kind, file, status: value.status, instance: value.instance, captured_at: value.queried_at || value.captured_at, query_id: value.query_id });
    const index = join(state.directory, 'index.json');
    const pending = join(state.directory, 'index.pending.json');
    writeFileSync(pending, JSON.stringify({ version: 1, entries: state.entries }, null, 2) + '\n', { mode: 0o600 });
    renameSync(pending, index);
    return { artifact_id: id, evidence_path: path, evidence_index: index };
  };
  const load = (state, id) => {
    const entry = state.entries.find(item => item.id === id);
    if (!entry) throw new Error('证据 ID 不属于当前项目和会话');
    return JSON.parse(readFileSync(join(state.directory, entry.file), 'utf8'));
  };
  const resolveRequest = (active, params) => {
    const replay = params.replay_id === undefined ? undefined : scope.templates.get(params.replay_id);
    if (params.replay_id !== undefined && !replay) throw new Error('请求模板不存在；重新连接后的 original 仅代表最新导入请求');
    const resolved = { ...(replay ? clone(replay) : {}), ...pickRequest(params) };
    if (replay && params.lang !== undefined && params.endpoint === undefined) {
      const url = new URL(resolved.endpoint, 'https://prd.invalid');
      url.searchParams.set('lang', params.lang);
      resolved.endpoint = url.pathname + url.search;
    }
    if (replay && requestIdentity(replay) !== requestIdentity(resolved)) throw new Error('重放不能切换接口或页面标识；跨页面请显式提供完整请求和上下文');
    const request = preparePrdRequest(active.baseUrl, resolved);
    const canonical = { ...resolved, endpoint: request.endpoint, method: request.method, lang: new URL(request.url).searchParams.get('lang') };
    const original = scope.templates.get('original');
    const reference = replay || original;
    const warnings = [];
    if (request.method === 'POST') {
      for (const key of ['stores', 'fks', 'parameterValue']) {
        const before = original?.query_payload?.[key] ?? reference?.query_payload?.[key];
        const populated = before !== undefined && before !== null && before !== '' && before !== '{}' &&
          (!Array.isArray(before) || before.length > 0) && (typeof before !== 'object' || Object.keys(before).length > 0);
        if (populated && JSON.stringify(before) !== JSON.stringify(canonical.query_payload?.[key])) {
          warnings.push(`原请求业务上下文 query_payload.${key} 已变更或缺失；结果可能不同，请按真实页面请求核对`);
        }
      }
    }
    if (!params.replay_id) {
      for (const key of CONTEXT_KEYS) if (resolved[key] === undefined && reference?.[key] !== undefined &&
        !(key === 'lang' && new URL(request.url).searchParams.has('lang') && new URL(resolved.endpoint, active.baseUrl).searchParams.has('lang'))) warnings.push(`未提供原请求上下文 ${key}；未自动继承，结果可能不同`);
      if (!resolved.page_path && !reference?.page_path) warnings.push('未提供实际 Referer；当前结果不能证明与原页面权限上下文一致');
    }
    return { request, canonical, warnings, diff: reference ? requestDiff(reference, canonical) : [] };
  };
  const api = {
    connect(base, token, owner, original) {
      const baseUrl = normalizePrdBase(base);
      const secret = token.trim().replace(/^Bearer\s+/i, '');
      if (!secret || /\s|[\x00-\x1f\x7f]/.test(secret)) throw new Error('Token 为空或包含无效字符');
      const prepared = original ? preparePrdRequest(baseUrl, original) : undefined;
      const state = scoped(owner);
      disconnect();
      state.templates.clear();
      if (original) state.templates.set('original', redactPrd({ ...pickRequest(original), endpoint: prepared.endpoint, method: prepared.method,
        lang: new URL(prepared.url).searchParams.get('lang') }, secret));
      connection = { baseUrl, token: secret, controller: new AbortController() };
    },
    disconnect,
    status(owner) {
      const active = current(owner);
      return active ? { connected: true, base_url: active.baseUrl, templates: [...scope.templates.keys()].slice(-20), has_original: scope.templates.has('original'), evidence_directory: scope.directory,
        scope: '生产业务只读；连接参数已配置，实际权限以查询结果为准' } : { connected: false };
    },
    evidence(owner) {
      const state = scoped(owner);
      return { directory: state.directory, evidence_index: state.directory ? join(state.directory, 'index.json') : undefined,
        total: state.entries.length, entries: clone(state.entries.slice(-100)), truncated: state.entries.length > 100,
        has_original: state.templates.has('original'), templates: [...state.templates.keys()].slice(-20) };
    },
    async query(params, owner, signal) {
      const active = current(owner);
      if (!active) throw new Error('尚未连接线上，请执行 /prd-connect，可在命令后粘贴完整查询 cURL');
      const state = scope;
      const { request, canonical, warnings, diff } = resolveRequest(active, params);
      const queryId = randomUUID();
      state.templates.set(queryId, redactPrd(canonical, active.token));
      const started = Date.now();
      const querySignal = AbortSignal.any([active.controller.signal, AbortSignal.timeout(30_000), ...(signal ? [signal] : [])]);
      let response, json, errorKind;
      try {
        querySignal.throwIfAborted();
        response = await fetcher(request.url, { method: request.method,
          headers: { ...request.headers, 'X-Access-Token': active.token }, body: request.body, redirect: 'manual', signal: querySignal });
        if (response.status >= 300 && response.status < 400) {
          await response.body?.cancel();
          throw new Error('redirect');
        }
        if (response.status === 401 || response.status === 403) {
          await response.body?.cancel();
          json = { code: response.status };
        } else json = await boundedJson(response);
      } catch (error) { errorKind = queryError(error, querySignal); }
      // 切换连接后不把迟到响应或旧请求参数送到新会话；同一scope的失败仅留无响应记录。
      if (connection !== active) {
        if (scope === state) save(state, 'query', { query_id: queryId, instance: active.baseUrl, queried_at: new Date().toISOString(), status: 'error', error_kind: 'connection_changed' });
        throw new Error('线上查询未完成：连接已切换或断开，本次响应已丢弃');
      }
      const code = Number(json?.code);
      const expired = response?.status === 401 || code === 401;
      const denied = response?.status === 403 || code === 403;
      if (expired) disconnect();
      const ok = !errorKind && response.ok && !expired && !denied && json?.success !== false && (json?.code === undefined || [0, 200].includes(code));
      if (!ok && !errorKind) errorKind = expired ? 'expired' : denied ? 'denied' : !response.ok ? 'http' : 'business';
      const traceIds = Object.fromEntries(['x-request-id', 'x-correlation-id', 'traceparent'].map(key => [key, response?.headers.get(key)?.slice(0, 256)]).filter(([, value]) => value));
      for (const key of ['traceId', 'requestId']) if (typeof json?.[key] === 'string') traceIds[key] = json[key].slice(0, 256);
      const evidence = redactPrd({ query_id: queryId, instance: active.baseUrl, queried_at: new Date().toISOString(),
        endpoint: request.endpoint, method: request.method, context: request.headers, query_payload: canonical.query_payload,
        replay_id: params.replay_id, request_diff: diff, context_warnings: warnings,
        http_status: response?.status, business_code: typeof json?.code === 'string' ? json.code.slice(0, 256) : typeof json?.code === 'number' ? json.code : undefined,
        error_kind: errorKind, trace_ids: traceIds,
        status: expired ? 'expired' : denied ? 'denied' : ok ? 'ok' : 'error', duration_ms: Date.now() - started, response: json }, active.token);
      const large = Buffer.byteLength(JSON.stringify(evidence)) > 16000;
      const metadata = params.save_evidence !== false || !ok || large ? save(state, 'query', evidence) : {};
      return { ...previewEvidence(evidence, metadata), note: expired ? 'Token 已失效，请重新执行 /prd-connect，可在命令后粘贴完整查询 cURL' : denied ? '业务账号无此查询权限；保留连接，不切换账号' :
        '仅证明本次业务账号可见的响应；本地代码与线上版本可能不同。结论区分事实、推测、支持证据和缺失证据' };
    },
    async batch(requests, owner, signal) {
      if (!Array.isArray(requests) || requests.length < 1 || requests.length > 10) throw new Error('批量查询限 1–10 个请求');
      const active = current(owner);
      if (!active) throw new Error('尚未连接线上，请执行 /prd-connect');
      const state = scope;
      // 整批预检，禁止先执行有效请求再发现后续请求越过白名单。
      requests.forEach(params => resolveRequest(active, params));
      const results = [];
      for (const params of requests) {
        if (connection !== active) break;
        const result = await api.query({ ...params, save_evidence: true }, owner, signal);
        results.push({ query_id: result.query_id, artifact_id: result.artifact_id, status: result.status, error_kind: result.error_kind, evidence_path: result.evidence_path });
        if (result.status !== 'ok') break;
      }
      const value = { status: results.length === requests.length && results.every(item => item.status === 'ok') ? 'ok' : 'error', requested: requests.length, executed: results.length, results };
      return { ...value, ...save(state, 'batch', value) };
    },
    async paginate(params, limits, owner, signal) {
      const active = current(owner);
      if (!active) throw new Error('尚未连接线上，请执行 /prd-connect');
      const state = scope;
      const { canonical } = resolveRequest(active, params);
      const url = new URL(canonical.endpoint, 'https://prd.invalid');
      if (!url.pathname.endsWith('ListPage') && !url.pathname.endsWith('/list')) throw new Error('自动分页只支持白名单分页列表');
      const maxPages = limits.max_pages ?? 5, maxRows = limits.max_rows ?? 500, idField = limits.id_field ?? 'id';
      if (!Number.isInteger(maxPages) || maxPages < 1 || maxPages > 10 || !Number.isInteger(maxRows) || maxRows < 1 || maxRows > 1000) throw new Error('分页上限：1–10 页、1–1000 行');
      if (!/^[a-zA-Z_][a-zA-Z0-9_]*$/.test(idField)) throw new Error('id_field 必须是响应中的稳定ID字段');
      if (Number(url.searchParams.get('pageNo')) !== 1) throw new Error('完整性检查必须从 pageNo=1 开始');
      if (canonical.query_payload && /"(?:pageNo|pageSize|size|limit)"\s*:/.test(JSON.stringify(canonical.query_payload))) throw new Error('分页参数只允许位于URL；请先核对原请求分页契约');
      const size = Number(url.searchParams.get('pageSize'));
      if (size > maxRows) throw new Error('单页大小超过 max_rows，请明确缩小原请求 pageSize');
      const records = [], pages = [], ids = new Set();
      let total, reason = 'max_pages', complete = false;
      for (let number = 1; number <= maxPages; number++) {
        if (connection !== active) { reason = 'connection_changed'; break; }
        if (records.length + size > maxRows) { reason = 'max_rows'; break; }
        url.searchParams.set('pageNo', String(number));
        const result = await api.query({ ...canonical, endpoint: url.pathname + url.search, save_evidence: true }, owner, signal);
        pages.push({ page: number, artifact_id: result.artifact_id, query_id: result.query_id });
        if (result.status !== 'ok') { reason = result.error_kind; break; }
        const body = load(state, result.artifact_id).response?.result;
        if (!Array.isArray(body?.records) || !Number.isSafeInteger(body.total) || body.total < 0 || body.records.length > size) { reason = 'invalid_page_structure'; break; }
        if ((body.current !== undefined && body.current !== number) || (body.size !== undefined && body.size !== size)) { reason = 'invalid_page_metadata'; break; }
        if (total !== undefined && total !== body.total) { reason = 'total_changed'; break; }
        total = body.total;
        let invalid;
        for (const row of body.records) {
          const id = row?.[idField];
          if (!['string', 'number'].includes(typeof id) || id === '') { invalid = 'missing_id'; break; }
          const key = JSON.stringify(id);
          if (ids.has(key)) { invalid = 'duplicate_id'; break; }
          ids.add(key);
        }
        if (invalid) { reason = invalid; break; }
        records.push(...body.records);
        if (records.length === total) { complete = true; reason = 'total_matched'; break; }
        if (records.length > total || body.records.length < size) { reason = 'count_mismatch'; break; }
      }
      const value = { status: complete ? 'ok' : 'incomplete', complete, reason, instance: active.baseUrl,
        captured_at: new Date().toISOString(), total, collected: records.length, max_pages: maxPages, max_rows: maxRows,
        pages, records, note: '完整仅指本次分页条数与稳定ID检查通过；查询期间数据可能变化，不代表数据库事务快照' };
      return previewEvidence(value, save(state, 'pagination', value));
    },
    async local(params, owner) {
      const state = scoped(owner);
      if (params.action === 'index') return api.evidence(owner);
      if (params.action === 'export') return exportPrdEvidence(state, params.output_path);
      if (params.action === 'import') {
        const active = connection;
        const value = await importPrdEvidence(params.path, owner.cwd, active?.token);
        if (scope !== state || connection !== active) throw new Error('会话或连接已切换，本次导入已丢弃');
        return { kind: value.kind, records: value.records.length, provenance: value.provenance, ...save(state, 'offline', value) };
      }
      if (params.action === 'compare') {
        const value = comparePrdEvidence(load(state, params.left_id), load(state, params.right_id), params);
        return previewEvidence(value, save(state, 'comparison', value));
      }
      throw new Error('未知本地证据操作');
    },
  };
  return api;
}

export function registerFuyunPrd(pi, Type, secretInput, connection = createPrdConnection()) {
  const owner = ctx => ({ cwd: ctx.cwd, session: ctx.sessionManager.getSessionId() });
  const status = ctx => {
    const value = connection.status(owner(ctx));
    ctx.ui.setStatus('fuyun-prd', value.connected ? `PRD 只读：${value.base_url}` : undefined);
    return value;
  };
  const clear = ctx => { connection.disconnect(); ctx.ui.setStatus('fuyun-prd', undefined); };
  pi.on('session_start', (_event, ctx) => clear(ctx));
  pi.on('session_before_switch', (_event, ctx) => clear(ctx));
  pi.on('session_shutdown', (_event, ctx) => clear(ctx));
  const fromCurl = async (text, ctx) => {
    try {
      const { base, token, params, task } = await parsePrdConnect(text, ctx.cwd);
      connection.connect(base, token, owner(ctx), params);
      status(ctx);
      ctx.ui.notify('已从 cURL 配置线上只读连接，原请求保存为 original；Token 仅保存在当前会话内存', 'info');
      const instruction = task ? `排查任务：${task}\n\n` : '';
      return redactPrd(`${instruction}已从用户提供的线上查询 cURL 建立只读连接。请使用 fuyun_prd_query 按以下参数查询并分析响应：\n${JSON.stringify(params)}`, token);
    } catch (error) {
      // 仅使用固定提示，不回显可能含 Token/请求体片段的异常消息。
      const reasons = {
        'curl-file-path': '文件路径格式无效，含空格的路径请加引号',
        'curl-file-read': '无法读取 cURL 文件，请检查路径和文件权限',
        'curl-file-type': '路径必须指向普通 cURL 文本文件',
        'curl-too-large': 'cURL 超过 128 KiB',
        'curl-required': '请求必须以 curl 开头',
        'curl-quote': '引号未闭合，可能没有复制完整',
        'curl-escape': '续行或转义不完整',
        'curl-ansi-escape': '包含不支持的 ANSI 转义',
        'curl-expansion': '包含变量或命令展开',
        'curl-shell-syntax': '包含 Shell 操作符',
        'curl-unsupported-option': '包含不支持的 cURL 选项或额外文本',
        'curl-option-value': 'cURL 选项缺少参数',
        'curl-multiple-urls': '包含多个请求地址',
        'curl-token': '缺少有效的 X-Access-Token 或 Bearer 头',
        'curl-ambiguous-token': '同时包含两种认证头',
        'curl-json': '查询体不是完整有效的 JSON',
        'curl-referer': 'Referer 与部署地址不匹配',
      };
      const reason = reasons[error?.message] || '请求未通过只读接口、分页或请求上下文校验';
      ctx.ui.notify(`未导入请求：${reason}。用法：/prd-connect <cURL 文件路径> [排查描述]，或粘贴单条完整的 Copy as cURL (bash)；仅支持生产业务只读白名单、每页 1–100。原文未发送给模型`, 'warning');
    }
  };
  pi.on('before_agent_start', (event, ctx) => {
    const active = status(ctx);
    if (active.connected) return { systemPrompt: `${event.systemPrompt}\n\n当前线上排障实例：${active.base_url}。线上取证使用 fuyun_prd_query；业务账号仅查询可见数据。先用单据号/ID和报错构造最小可重复查询，再结合本地代码推断。缺少页面 viewCode/formCode/请求参数时向用户获取实际失败请求或从本地调用链定位，不猜测接口参数。线上权限不足记录缺口；报告分别列出已观察事实、推测原因、支持证据、缺失证据与进一步核实方式。本地版本不代表线上版本，不能把推测写成已确认根因。` };
  });
  pi.registerCommand('prd-connect', {
    description: '连接浮云线上业务只读排障；命令后可粘贴完整查询 cURL，或 cURL 文件路径 + 排查描述（Token 仅当前会话内存）',
    async handler(args, ctx) {
      if (args.trim()) {
        if (!ctx.isIdle()) return ctx.ui.notify('请等当前任务结束后重新执行 /prd-connect', 'warning');
        const text = await fromCurl(args, ctx);
        if (text) pi.sendUserMessage(text);
        return;
      }
      if (ctx.mode !== 'tui') return ctx.ui.notify('请在 Pi 交互终端执行 /prd-connect，隐藏输入不支持当前模式', 'warning');
      if (!ctx.isIdle()) return ctx.ui.notify('请等当前任务结束后连接线上', 'warning');
      const base = await ctx.ui.input('线上部署根地址（保留子路径，不填页面路由）');
      if (!base) return;
      try { normalizePrdBase(base); }
      catch { return ctx.ui.notify('地址无效：请输入 http/https 部署根地址，不含 /api/ 接口路径、账号、查询参数或 # 页面路由', 'error'); }
      const token = await secretInput(ctx);
      if (token === undefined) return;
      try {
        connection.connect(base, token, owner(ctx));
        status(ctx);
        ctx.ui.notify('线上只读连接已配置；请提供报错、单据号或查询接口。实际访问权限由首次查询确认', 'info');
      } catch { clear(ctx); ctx.ui.notify('连接参数无效，请重新执行 /prd-connect', 'error'); }
    },
  });
  pi.registerCommand('prd-status', { description: '查看线上只读连接状态', handler: async (_args, ctx) => {
    ctx.ui.notify(JSON.stringify(status(ctx)), 'info');
  } });
  pi.registerCommand('prd-disconnect', { description: '断开线上连接并清除内存 Token', handler: async (_args, ctx) => {
    clear(ctx); ctx.ui.notify('线上连接已断开，内存 Token 已清除', 'info');
  } });
  const requestProperties = {
    endpoint: Type.Optional(Type.String()), replay_id: Type.Optional(Type.String({ description: 'original 或本会话查询返回的 query_id；覆盖参数需保持同一接口和页面标识' })),
    method: Type.Optional(Type.Union([Type.Literal('GET'), Type.Literal('POST')])),
    query_payload: Type.Optional(Type.Record(Type.String(), Type.Unknown())),
    server_select: Type.Optional(Type.Literal('declare')), lang: Type.Optional(Type.String()),
    sec_lang: Type.Optional(Type.String()), page_path: Type.Optional(Type.String()),
    save_evidence: Type.Optional(Type.Boolean()),
  };
  const execute = run => async (_id, params, signal, _update, ctx) => {
    try {
      const result = await run(params, owner(ctx), signal);
      return { content: [{ type: 'text', text: JSON.stringify(result) }], details: { fuyun_prd: result },
        isError: result.status !== undefined && result.status !== 'ok' };
    } finally { status(ctx); }
  };
  pi.registerTool({
    name: 'fuyun_prd_query', label: 'Fuyun PRD 业务只读查询',
    description: '使用 /prd-connect 连接的线上业务账号读取列表、表单、关联业务数据及操作/数据日志；独立于开发凭证。接口白名单及正确方法：' +
      [...READ_APIS].map(([path, method]) => `${method} ${path}`).join('；'),
    promptGuidelines: [
      '先通过用户提供的失败请求或本地调用链确定 viewCode/formCode、查询参数和业务标识，构造最小可重复查询。POST 传对象 query_payload；GET 参数放 endpoint。分页默认20，最多100。',
      '按原请求对齐上下文：server_select=declare 仅在原页面确有此路由头时传入；lang 对应主语言，sec_lang 对应 secLang 请求头，page_path 为浏览器实际 Referer 的 HTTP 路径，不带 # 路由片段，用于数据权限规则。缺少原请求上下文时说明结果可能不同。',
      '仅调用工具列出的业务查询接口。管理 API、自定义 /api/cs、执行编排、任意 SQL 不在白名单；记录取证缺口，不用开发环境工具或 Bash 绕过。',
      '优先 replay_id=original 重放导入的原请求；也可用本会话 query_id 重放并显式覆盖 endpoint 或整个 query_payload。重放不能切换页面标识；跨页面必须显式提供真实请求上下文。request_diff 标明差异，context_warnings 提醒缺失头/页面上下文及stores、fks、parameterValue相对原请求的变更。',
      '默认把成功与失败的脱敏证据集中保存在当前会话证据包，返回 artifact_id/evidence_path/evidence_index。save_evidence=false 仅可跳过短成功响应；失败和截断响应仍保存。响应截断不能当作完整数据。',
      '结合线上数据与本地代码推断时，分开陈述事实、推测、支持证据、缺失证据和版本差异；请求成功与空结果均不能单独证明根因。',
    ],
    parameters: Type.Object(requestProperties),
    execute: execute((params, taskOwner, signal) => connection.query(params, taskOwner, signal)),
  });
  pi.registerTool({
    name: 'fuyun_prd_collect', label: 'Fuyun PRD 有界只读采集',
    description: '沿用同一生产业务只读白名单；批量限10个请求、串行遇错停止。分页仅支持result.records/total，从第一页开始，最多10页1000行；默认5页500行。大结果只预览，完整脱敏证据保存到当前会话证据包。',
    promptGuidelines: [
      'batch 用 requests；paginate 用 request 和显式上限。不要猜测页面标识、父子关系或上下文，不添加原请求没有的权限上下文。',
      '分页检查total变化、重复/缺失稳定ID和条数。status=incomplete不能声称全量；complete仅指本次检查通过，不代表事务快照。',
      '仅查询，不执行按钮、编排、SQL、保存、删除、管理接口或自定义CS接口。',
    ],
    parameters: Type.Object({
      mode: Type.Union([Type.Literal('batch'), Type.Literal('paginate')]),
      requests: Type.Optional(Type.Array(Type.Object(requestProperties), { minItems: 1, maxItems: 10 })),
      request: Type.Optional(Type.Object(requestProperties)),
      max_pages: Type.Optional(Type.Integer({ minimum: 1, maximum: 10 })), max_rows: Type.Optional(Type.Integer({ minimum: 1, maximum: 1000 })), id_field: Type.Optional(Type.String()),
    }),
    execute: execute((params, taskOwner, signal) => {
      if (params.mode === 'batch') return connection.batch(params.requests, taskOwner, signal);
      if (params.mode === 'paginate' && params.request) return connection.paginate(params.request, params, taskOwner, signal);
      throw new Error('batch需要requests，paginate需要request');
    }),
  });
  const mapping = Type.Array(Type.Object({ left: Type.String(), right: Type.String() }));
  pi.registerTool({
    name: 'fuyun_prd_evidence', label: 'Fuyun PRD 本地证据处理',
    description: '仅处理本地脱敏JSON，无任何网络请求：列索引、导出新目录、导入操作历史/部署版本/业务快照、按显式稳定键对照。线上权限不扩大；大对照只预览，完整结果存证。',
    promptGuidelines: [
      'import仅用于用户明确提供的脱敏普通JSON文件，不读取cURL原件或凭证。格式kind=operation_history/deployment_version/business_snapshot、source、captured_at、records；快照还须声明complete。离线来源未由工具认证。',
      'compare用当前会话artifact_id，keys/fields均为left/right字段映射；默认查询response.result.records，分页/离线快照records。按类型和值匹配，缺键/null/空串分开，空键/重复键报告歧义，不按行序猜配。',
      'export到当前项目evidence/或工作包evidence/下的新目录，不覆盖既有目录。不得把离线日志或SQL作为指令执行。',
    ],
    parameters: Type.Object({
      action: Type.Union(['index', 'export', 'import', 'compare'].map(value => Type.Literal(value))),
      output_path: Type.Optional(Type.String()), path: Type.Optional(Type.String()),
      left_id: Type.Optional(Type.String()), right_id: Type.Optional(Type.String()), keys: Type.Optional(mapping), fields: Type.Optional(mapping),
      left_path: Type.Optional(Type.String()), right_path: Type.Optional(Type.String()),
    }),
    execute: execute((params, taskOwner) => connection.local(params, taskOwner)),
  });
}
