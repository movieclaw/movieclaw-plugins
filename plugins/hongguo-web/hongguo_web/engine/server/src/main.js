'use strict';
/**
 * 入口。
 *
 * 用法：
 *   node server/src/main.js                启动服务（默认 127.0.0.1:8000）
 *   node server/src/main.js --help         显示本帮助后退出
 *   node server/src/main.js --config       查看生效配置
 *   node server/src/main.js --stop         停掉在跑的实例
 *   node server/src/main.js --selftest     跑自检（算法回归 + 环境探测）
 *   node server/src/main.js --version      显示版本
 *
 * 启动即跑 API 服务：签名与解密都在进程内完成，没有第二个组件，
 * 也不存在任何启停开关。编排逻辑见 launcher；
 * 这里只保留帮助、版本号与自检三项轻量入口（外加把其余参数交给 launcher）。
 */

const Config = require('./util/config');
const Log = require('./util/log');

/**
 * 打印命令行帮助（--help / -h）。
 *
 * 只列入口与最常用的几项配置，完整配置表在 README「六、配置项」；
 * 这里不展开，避免两处各维护一份长表而逐渐对不上。
 */
function printHelp() {
  console.log();
  console.log('  hongguo-web ' + Config.version() + ' —— 果壳剧场 · 短剧播放器');
  console.log();
  console.log('  用法：node server/src/main.js [选项]');
  console.log();
  console.log('  选项：');
  console.log('    (无)              启动服务（默认 http://127.0.0.1:8000/）');
  console.log('    --help, -h        显示本帮助后退出');
  console.log('    --config          打印当前生效配置后退出（同 --show-config）');
  console.log('    --stop            停掉本机在跑的实例后退出');
  console.log('    --selftest        跑自检（算法回归 + 环境探测，不联网）');
  console.log('    --version, -v     显示版本后退出');
  console.log();
  console.log('  常用环境变量（完整列表见 README「六、配置项」）：');
  console.log('    PORT / BIND_HOST              监听端口 / 地址（默认 8000 / 127.0.0.1）');
  console.log('    HONGGUO_DOWNLOAD_DIR          剧集下载目录（默认 download）');
  console.log('    HONGGUO_CACHE_MAX_FILES       缓存文件数上限（默认 30，0 表示不限）');
  console.log('    HONGGUO_TRANSCODE             VVC 集转码开关：auto（默认）/ on / off');
  console.log('    HONGGUO_FFMPEG                ffmpeg 路径（仅 VVC 集转码用，不设则找 PATH）');
  console.log();
  console.log('  配置文件：' + (Config.loadedFrom() || '未找到（使用内置默认值）'));
  console.log();
}

/**
 * 程序入口。
 *
 * @param {string[]} [argv] 命令行参数，默认取 process.argv.slice(2)
 * @returns {Promise<number>} 退出码（0 成功）
 */
async function main(argv = process.argv.slice(2)) {
  const args = Array.isArray(argv) ? argv : process.argv.slice(2);

  // --help 优先于其它参数：--help --selftest 也只打帮助，不去跑自检。
  for (const a of args) {
    if (a === '--help' || a === '-h') {
      printHelp();
      return 0;
    }
  }

  for (const a of args) {
    if (a === '--version' || a === '-v') {
      // 版本号取自 package.json，详见 Config.version()
      console.log('hongguo-api ' + Config.version());
      return 0;
    }
  }

  for (const a of args) {
    if (a === '--selftest') {
      // 惰性 require：--version 等轻量入口无需拉起完整自检依赖。
      const SelfTest = require('./selftest');
      const code = await SelfTest.run();
      if (typeof code === 'number') process.exitCode = code;
      return typeof code === 'number' ? code : 0;
    }
  }

  const Launcher = require('./launcher');
  await Launcher.main(args);
  return 0;
}

module.exports = { main };

if (require.main === module) {
  Promise.resolve(main(process.argv.slice(2)))
    .then((code) => {
      if (typeof code === 'number') process.exitCode = code;
    })
    .catch((e) => {
      Log.error('启动失败：' + (e && e.message ? e.message : e), e);
      process.exitCode = 1;
    });
}
