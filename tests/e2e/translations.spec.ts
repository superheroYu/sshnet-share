import { readdirSync, readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import { localeText } from "../../src/i18n/localeText";
import { displayBackendDetail } from "../../src/lib/display";

const english = localeText["en-US"];
const chinese = /[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]/;

function translate(text: string) {
  return displayBackendDetail(text, english);
}

// The string literals inside the parentheses that open at `start`.
function literalsInCall(source: string, start: number) {
  const token = /"((?:[^"\\]|\\[\s\S])*)"|[()]/g;
  token.lastIndex = start;
  const literals: string[] = [];
  let depth = 0;
  for (let match = token.exec(source); match; match = token.exec(source)) {
    if (match[0] === "(") {
      depth += 1;
    } else if (match[0] === ")") {
      depth -= 1;
      if (depth === 0) break;
    } else {
      literals.push(match[1]);
    }
  }
  return literals;
}

// App events use literals or the shared `const NAME: &str` texts. Tray notifications
// are already written in the selected language by the backend.
function backendEventTexts() {
  const texts = new Set<string>();
  for (const file of readdirSync("src-tauri/src")) {
    if (!file.endsWith(".rs") || file === "tests.rs" || file === "tray.rs") continue;
    const source = readFileSync(`src-tauri/src/${file}`, "utf8").split(/^#\[cfg\(test\)\]\r?\nmod /m)[0];
    for (const call of source.matchAll(/\bpush_app_event(?=\()/g)) {
      for (const literal of literalsInCall(source, call.index + call[0].length)) texts.add(literal);
    }
    for (const constant of source.matchAll(/\bconst \w+: &(?:'static )?str\s*=\s*"((?:[^"\\]|\\[\s\S])*)"/g)) {
      texts.add(constant[1]);
    }
  }
  return [...texts]
    .filter((text) => chinese.test(text))
    // Format arguments are counts in app events.
    .map((text) => text.replace(/\{[^}]*\}/g, "3"));
}

test("translates recorded SSH config events after a switch to English", () => {
  const { messages } = localeText["zh-CN"];
  for (const key of [
    "sshConfigHostGoneTitle", "sshConfigHostGone", "sshConfigStaleTitle", "sshConfigStale",
  ] as const) {
    expect(translate(messages[key])).toBe(english.messages[key]);
  }
});

test("translates every app event of the backend into English", () => {
  const texts = backendEventTexts();
  // Known examples of each form, so that a broken extraction cannot pass.
  expect(texts).toEqual(expect.arrayContaining([
    "诊断包已导出",
    "已导出 3 行日志，脱敏 3 处。",
    "Host Key 已替换",
    "隧道已断开，正在重连",
    "本地代理已更换，已暂停自动恢复。请核实代理后手动启动隧道。",
  ]));
  expect(texts.filter((text) => chinese.test(translate(text)))).toEqual([]);
});

test("translates backend errors together with their path and cause", () => {
  for (const [source, expected] of [
    ["读取 known_hosts 失败 C:\\Data\\known_hosts：os error 5", "Could not read known_hosts C:\\Data\\known_hosts: os error 5"],
    ["恢复隧道失败：启动已取消。", "Could not restore the tunnel: The start was cancelled."],
    ["自动重连完成：Office SSH 反向隧道已启动。", "Automatic reconnect completed: Office SSH reverse tunnel started."],
    ["该服务器的远端端口已被 Home Lab 使用。", "Remote port on this server is already used by Home Lab."],
    [
      "隧道恢复记录 resume.json 暂时无法更新，配置未保存。请稍后重试，或先关闭该配置的自动重连。",
      "The restore record resume.json cannot be updated right now, so the profiles were not saved. Try again later, or turn off Auto reconnect for this profile first.",
    ],
    [
      "已保存的 SSH 密码暂时无法处理，配置未保存。请稍后重试，或先关闭“保存 SSH 密码”。",
      "The saved SSH password cannot be processed right now, so the profiles were not saved. Try again later, or turn off Save SSH password first.",
    ],
    ["该配置已被删除，未启动隧道。", "This profile was deleted, so the tunnel was not started."],
    ["启动前已停止或更改，未启动。", "Stopped or changed before the start, so the tunnel was not started."],
    ["检测到 1 个本地代理候选，已优先选择 127.0.0.1:7890。", "Found 1 local proxy candidate. Selected 127.0.0.1:7890."],
    [
      "SSH 认证失败：请检查用户名、密码/密钥，或服务器是否允许当前认证方式。 原始错误：ssh.exe 已退出：exit code: 255；Permission denied",
      "SSH authentication failed. Check the username, password/key, or whether the server allows this auth method. Original error: ssh.exe exited: exit code: 255; Permission denied",
    ],
    [
      "Office 已断开，将在 5 秒后第 1 次重连。 原因：ssh.exe 在确认端口前关闭了错误输出通道。；Connection reset",
      "Office disconnected. Retry 1 in 5 s. ssh.exe closed its error output before the port was confirmed.; Connection reset",
    ],
  ]) {
    expect(translate(source)).toBe(expected);
  }
  const unchanged = "读取 known_hosts 失败 C:\\Data\\known_hosts：os error 5";
  expect(displayBackendDetail(unchanged, localeText["zh-CN"])).toBe(unchanged);
});
