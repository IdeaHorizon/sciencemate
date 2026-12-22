/**
 * 「关于」页：能走到、说得出版本、**每一种检查结果都有一句话**。
 *
 * 扫源码而不是渲染：这几条问的是"接没接上"和"有没有漏掉一种局面" —— 渲染测试
 * 拿一个 mock status 跑一遍，漏掉的那几种局面根本不会被触发，照样全绿。
 */
import { readFileSync } from "node:fs";
import { test } from "node:test";
import assert from "node:assert/strict";
import type { UpdateStatus } from "../../lib/api.ts";
import { sayWhatTheCheckFound } from "./say-what-the-check-found.ts";

const strip = (s: string) => s.replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "");
const PANEL = strip(readFileSync("src/features/update/AboutPanel.tsx", "utf8"));
const PAGE = strip(readFileSync("src/app/(workspace)/settings/about/page.tsx", "utf8"));
const NAV = strip(readFileSync("src/features/settings/components/SettingsShell.tsx", "utf8"));
const HOOK = strip(readFileSync("src/features/update/useUpdate.ts", "utf8"));
/** 「更新」那一行说的话住在这里（纯函数，能按行为测）；面板调它。 */
const SAYS = strip(readFileSync("src/features/update/say-what-the-check-found.ts", "utf8"));

test("there is a way in: the route renders the panel and settings navigation links to it", () => {
  assert.match(PAGE, /<AboutPanel \/>/, "/settings/about 这个路由没渲染关于页");
  assert.match(NAV, /href: "\/settings\/about"/,
    "设置导航里没有「关于」—— 页面做了但没有入口，等于没做");
});

test("it says which version is installed, and where that version came from", () => {
  assert.match(PANEL, /status\.installed_version/, "没显示装着的版本 —— 这是这一页存在的理由");
  assert.match(PANEL, /status\.installed_from/, "没说这一版从哪来（自更新载荷 / 安装包自带 / 源码目录）");
});

test("checking again is a button, and it really asks the backend", () => {
  assert.match(PANEL, /onClick=\{\(\) => void check\(\)\}/, "「检查更新」没接上 check()");
  assert.match(HOOK, /api\.getUpdateStatus\(signal\)/, "没有发起可取消的更新检查");
  assert.match(HOOK, /await refetch\(/, "手动检查没有以共享查询重新检查");
});

/**
 * 这一条是这一页和横幅的**分水岭**。
 *
 * 横幅查不到更新源时一个字都不说（它是提醒，不该在界面上留一条红）。但人按了
 * 「检查更新」之后，静默就变成了谎：「没检查」和「检查过了、已经是最新」在屏幕上
 * 长得一模一样，而这两件事该做的完全相反。
 */
test("every outcome of a check has something to say — including the ones that failed", () => {
  for (const [needle, what] of [
    ["已是最新", "查到了、没有新版本"],
    ["有新版本", "查到了、有新版本"],
    ["已下载，重启后生效", "更新下好了等重启"],
    ["需要重新安装|要重新安装", "这次改了壳、得重装"],
    ["无法连接更新服务器", "源不可达（离线 / 地址到不了）"],
    ["检查失败：", "后端自己报了错"],
    ["正在发布", "更新的一版还在发布页上传着（still_publishing）"],
    ["请用 git 更新", "这是源码目录直接跑的"],
  ] as const) {
    assert.match(PANEL + SAYS, new RegExp(needle), `「${what}」这种结果没有对应的一句话`);
  }
  assert.match(PANEL, /检查更新失败：/, "请求本身失败了（离线、后端没起）时没有一句话");
});

test("the update row really says what the check found", () => {
  assert.match(PANEL, /<small>\{sayWhatTheCheckFound\(status, phase, lastChecked, t\)\}<\/small>/,
    "「更新」那一行没接上 sayWhatTheCheckFound —— 那一页的话说给谁听");
});

/**
 * 2026-09-27：0.5.5 在发布页上一个文件一个文件地传了大半天。后端答的是「现在装得上的
 * 最新一版」，更新的那版列在 `still_publishing`。「已是最新」「有新版本 X」之后不跟一句，
 * 就把「新版就在路上」藏掉了。按行为测：喂状态，看它说什么。
 */
const zh = (p: { zh: string }) => p.zh;
const checked = (over: Partial<UpdateStatus> = {}): UpdateStatus => ({
  installed_version: "0.5.4", installed_from: "payload", self_updatable: true, available_version: null,
  staged_version: null, source: "https://h/m", reachable: true, error: null, error_kind: null, error_cause: null,
  apply_error: null,
  checked_at: "", notes: "", shell: null, shell_update: null, reinstall_url: null, still_publishing: [], just_updated: null, ...over,
});

test("a newer release that is still uploading is said after 'up to date' and after 'available'", () => {
  assert.match(sayWhatTheCheckFound(checked({ still_publishing: ["v0.5.5"] }), "idle", null, zh),
    /^已是最新。v0\.5\.5 正在发布，请稍后再检查。$/);
  assert.match(sayWhatTheCheckFound(checked({ installed_version: "0.5.3", available_version: "0.5.4",
                                              still_publishing: ["v0.5.5"] }), "idle", null, zh),
    /^有新版本 0\.5\.4。v0\.5\.5 正在发布/);
  assert.equal(sayWhatTheCheckFound(checked(), "idle", null, zh), "已是最新。",
    "没有在传的版本时多说了一句");
});

test("a failed update that was already staged is surfaced, not swallowed", () => {
  assert.match(PANEL, /status\.apply_error/,
    "上一次更新没装上（apply_error）时这一页不说 —— 那条信息后端算了没人用");
});

test("the busy states disable the buttons, so a second click cannot start a second install", () => {
  assert.match(PANEL, /const busy = phase === "checking" \|\| phase === "installing" \|\| phase === "restarting";/,
    "没有一个统一的「正在忙」判据");
  assert.ok((PANEL.match(/disabled=\{busy\}/g) || []).length >= 2, "按钮在忙的时候还能点");
});

/**
 * 2026-10-19：英文界面上一离线，「更新」那一行写着 `Check failed: 拿不到更新信息：…` ——
 * 那句是后端的中文诊断原文，两种语言都原样插了进去。现在后端按这一屏的语言说那句话；
 * 异常原文（`error_cause`）不拼进那一行，折在「技术细节」里 —— 报 bug 时要的正是它。
 */
const en = (p: { en: string }) => p.en;
const HAN = /[一-鿿]/;

test("a failed check says the backend's sentence, and the raw cause stays in the details", () => {
  const offline = sayWhatTheCheckFound(checked({
    reachable: false, error: "Could not reach the update server. Check your network connection.",
    error_kind: "unreachable", error_cause: "ConnectError: [Errno 8] nodename nor servname provided",
  }), "idle", null, en);
  assert.equal(offline, "Check failed: Could not reach the update server. Check your network connection.");
  assert.doesNotMatch(offline, HAN, `离线那一下英文界面上写着中文：${offline}`);
  assert.doesNotMatch(offline, /ConnectError/, "异常原文拼进了那一行");
  assert.match(sayWhatTheCheckFound(checked({ reachable: false, error: "无法连接更新服务器，请检查网络。",
    error_kind: "unreachable", error_cause: "X" }), "idle", null, zh), /^检查失败：无法连接更新服务器，请检查网络。$/);
  assert.match(PANEL, /status\?\.error_cause \? \(\s*<details className="settings-technical">/,
    "异常原文没有地方看 —— 人拿什么去查");
});


test("a downloaded update takes priority over the still-available release", () => {
  assert.equal(sayWhatTheCheckFound(checked({ available_version: "0.5.15", staged_version: "0.5.15" }),
    "idle", null, zh), "更新 0.5.15 已下载，重启后生效。");
});

test("developer mode explains why the installed update is not running", () => {
  assert.match(sayWhatTheCheckFound(checked({ self_updatable: false, error_kind: "developer_mode",
    error: "正在使用开发者源码，请切回安装版。" }), "idle", null, zh), /切回安装版/);
});
