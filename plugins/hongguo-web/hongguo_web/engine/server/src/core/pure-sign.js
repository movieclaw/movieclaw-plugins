'use strict';
/**
 * 签名入口：为上游请求补齐注册身份，再交给 core/medusa-v5.js 计算三个签名头。
 *
 * 列表、搜索、详情与播放现在统一走同一条签名链（x-khronos / x-helios /
 * x-medusa），不再区分「六头」与「v5 播放」两套实现 —— 2026-12-24 起
 * 上游只接受当前客户端封装的 Medusa，旧封装一律返回空正文。
 *
 * 身份要求：搜索等接口会校验 query 里的 iid / device_id 是否为一对真实
 * 注册的匿名身份，随便填一个占位 iid 会被判空。因此这里统一从
 * service/playback-device 取注册身份（进程内缓存，不会每次都注册）。
 *
 * 注意：签名对 query 字节级敏感，sign() 返回的 url 必须原样用于发请求。
 */
const MedusaV5 = require('./medusa-v5');
const PlaybackDevice = require('../service/playback-device');

/**
 * 为一次请求签名。
 *
 * @param {string} base 不含 query 的接口 URL
 * @param {object} values query 参数（不含 _rticket，内部追加并抖动）
 * @param {Buffer|null} body 实际发送的请求体字节；GET 传 null
 * @param {number} [now] 毫秒时间戳，缺省取当前时间
 * @returns {Promise<{url: string, headers: object}>} 最终 URL（含 query）与三个签名头
 */
async function sign(base, values, body, now) {
  // iid 与 device_id 必须成对来自同一次注册：只补其中一个会得到不配对的
  // 身份，搜索等接口会直接返回空正文。调用方已自带完整配对身份时不覆盖。
  const needIdentity = !values.iid || !values.device_id || !values.cdid;
  const merged = Object.assign({}, values);
  if (needIdentity) {
    const identity = await PlaybackDevice.getPlaybackDevice();
    merged.device_id = identity.device_id;
    merged.iid = identity.iid;
    merged.cdid = identity.cdid;
  }
  return MedusaV5.sign({ base, values: merged, body, now });
}

/**
 * 播放取流签名。参数与历史上保持一致，内部等同于 sign()。
 *
 * @param {string} base 不含 query 的接口 URL
 * @param {object} values query 参数（不含 _rticket）
 * @param {Buffer|null} body 实际发送的请求体字节
 * @param {number} now 毫秒时间戳
 * @returns {Promise<{url: string, headers: object}>}
 */
async function signPlaybackV5(base, values, body, now) {
  return sign(base, values, body, now);
}

module.exports = {
  sign,
  signPlaybackV5,
  encode: MedusaV5.encode,
};