const axios = require('axios');
const express = require('express');
const fs = require('fs');
const yaml = require('js-yaml');
const { FileBox } = require('file-box');
const { WechatyBuilder } = require('wechaty');
const qrcode = require('qrcode');
const qrcodeTerminal = require('qrcode-terminal');

const config = yaml.load(fs.readFileSync('config.yaml', 'utf8'));
const appConfig = config.app || {};
const wechatConfig = config.wechat || {};
const apiBase = process.env.AGENT_MONITOR_API || `http://127.0.0.1:${appConfig.port || 18081}`;
const pushPort = Number(process.env.WECHATY_PUSH_PORT || 18080);
const whitelist = new Set(wechatConfig.whitelist || []);
if (wechatConfig.allow_file_helper) whitelist.add('filehelper');

const botOptions = { name: 'agent-monitor' };
if (process.env.WECHATY_PUPPET) {
  botOptions.puppet = process.env.WECHATY_PUPPET;
}
if (process.env.WECHATY_PUPPET_SERVICE_TOKEN) {
  botOptions.puppet = 'wechaty-puppet-service';
  botOptions.puppetOptions = { token: process.env.WECHATY_PUPPET_SERVICE_TOKEN };
}

const bot = WechatyBuilder.build(botOptions);
const contactCache = new Map();

function rememberContact(contact) {
  contactCache.set(contact.id, contact);
  contactCache.set(contact.name(), contact);
}

function resolveAllowedUser(contact) {
  const id = contact.id;
  const name = contact.name();
  console.log(`Wechat message from id=${id} name=${name}`);

  if (whitelist.has(id)) return id;
  if (whitelist.has(name)) return name;
  return null;
}

async function findContact(userId) {
  if (contactCache.has(userId)) return contactCache.get(userId);

  const byId = await bot.Contact.find({ id: userId });
  if (byId) return byId;

  const byName = await bot.Contact.find({ name: userId });
  if (byName) return byName;

  return null;
}

async function sendReply(contact, data) {
  if (data.type === 'image' && data.path) {
    await contact.say(FileBox.fromFile(data.path));
    return;
  }
  await contact.say(data.content || '空响应');
}

bot.on('scan', async (qrText, status) => {
  const qrPath = 'screenshots/wechat-login-qr.png';
  console.log(`Wechaty login QR status=${status}`);
  qrcodeTerminal.generate(qrText, { small: true });
  await qrcode.toFile(qrPath, qrText);
  console.log(`二维码已保存：${qrPath}`);
  console.log('请用微信扫码上面的终端二维码，或打开 PNG 图片扫码。');
});

bot.on('login', user => console.log(`Wechaty login: ${user.name()}`));
bot.on('logout', user => console.log(`Wechaty logout: ${user.name()}`));
bot.on('error', error => {
  console.error('Wechaty error:', error);
  if (String(error && error.stack || error).includes('wechat4u')) {
    console.error('当前账号疑似不支持 Web WeChat 登录。请改用 WECHATY_PUPPET_SERVICE_TOKEN，或换支持 Web 登录的微信号。');
  }
});

bot.on('message', async message => {
  if (message.self()) return;

  const contact = message.talker();
  rememberContact(contact);

  const userId = resolveAllowedUser(contact);
  if (!userId) return;
  if (message.type() !== bot.Message.Type.Text) return;

  const command = message.text().trim();
  if (!command) return;

  try {
    const response = await axios.post(
      `${apiBase}/api/wechat/command`,
      { user_id: userId, command },
      { timeout: 30000 }
    );
    await sendReply(contact, response.data);
  } catch (error) {
    console.error((error.response && error.response.data) || error.message);
    await contact.say(`Agent Monitor 调用失败：${error.message}`);
  }
});

const pushServer = express();
pushServer.use(express.json());
pushServer.post('/push', async (req, res) => {
  const { user_id, content, type, path } = req.body;
  try {
    const contact = await findContact(user_id);
    if (!contact) return res.status(404).json({ error: 'contact not found' });
    await sendReply(contact, { content, type, path });
    res.json({ status: 'ok' });
  } catch (error) {
    console.error((error.response && error.response.data) || error.message);
    res.status(500).json({ error: error.message });
  }
});

pushServer.listen(pushPort, () => console.log(`Wechaty push server: ${pushPort}`));
bot.start().catch(error => {
  console.error(error);
  if (String(error && error.stack || error).includes('wechat4u')) {
    console.error('当前账号疑似不支持 Web WeChat 登录。请改用 WECHATY_PUPPET_SERVICE_TOKEN，或换支持 Web 登录的微信号。');
  }
  process.exit(1);
});
