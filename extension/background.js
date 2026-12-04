// Background Service Worker cho Gemini Team Agent Bridge
// Đầu mối duy nhất giao tiếp với Bridge Server qua WebSocket (ws://127.0.0.1:8765/ws/extension)

const BRIDGE_URL = "http://127.0.0.1:8765";
const WS_BRIDGE_URL = "ws://127.0.0.1:8765";
const HEARTBEAT_INTERVAL_MS = 20000;
const BACKOFF_STEPS_MS = [1000, 2000, 5000, 10000];
const CONTENT_SCRIPT_FILES = [
  "lib/turndown.js",
  "lib/turndown-plugin-gfm.js",
  "content.js"
];

let bridgeToken = "";
let tokenLoaded = false;
let ws = null;
let pingTimer = null;
let reconnectTimer = null;
let isConnecting = false;
let backoffIndex = 0;

const tabBusyMap = new Set();
const lastTabErrorMap = new Map();

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function loadBridgeToken() {
  try {
    const data = await chrome.storage.local.get(["bridgeToken"]);
    bridgeToken = typeof data.bridgeToken === "string" ? data.bridgeToken.trim() : "";
  } catch (_) {
    bridgeToken = "";
  } finally {
    tokenLoaded = true;
  }
}

chrome.storage.onChanged.addListener((changes, areaName) => {
  if (areaName === "local" && changes.bridgeToken) {
    const nextVal = changes.bridgeToken.newValue;
    bridgeToken = typeof nextVal === "string" ? nextVal.trim() : "";
    tokenLoaded = true;
    backoffIndex = 0;
    if (bridgeToken) {
      ensureWebSocketConnected(true);
    } else {
      closeWebSocket();
    }
  }
});

function buildAuthHeaders(extraHeaders = {}) {
  return {
    ...extraHeaders,
    "X-Bridge-Token": bridgeToken
  };
}

function preventTabDiscard(tabId) {
  if (!tabId) return;
  chrome.tabs.update(tabId, { autoDiscardable: false }).catch(() => {});
}

async function ensureContentScriptAndSend(tabId, message) {
  preventTabDiscard(tabId);

  try {
    await chrome.tabs.sendMessage(tabId, { type: "PING_TAB" });
  } catch (_) {
    try {
      await chrome.scripting.executeScript({
        target: { tabId },
        files: CONTENT_SCRIPT_FILES
      });
    } catch (_) {}
  }

  for (let attempt = 0; attempt < 6; attempt++) {
    try {
      return await chrome.tabs.sendMessage(tabId, message);
    } catch (err) {
      if (attempt === 5) throw err;
      await sleep(300);
    }
  }
}

async function waitForTabComplete(tabId, timeoutMs = 20000) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    const tab = await chrome.tabs.get(tabId);
    if (tab.status === "complete") {
      await sleep(1000);
      return tab;
    }
    await sleep(400);
  }
  return await chrome.tabs.get(tabId);
}

async function acquireTabLock(tabId, waitMs = 4000) {
  const deadline = Date.now() + waitMs;
  while (tabBusyMap.has(tabId)) {
    if (Date.now() >= deadline) {
      return false;
    }
    await sleep(250);
  }
  tabBusyMap.add(tabId);
  return true;
}

async function resolveAskTargetTab(targetUrl, tabId) {
  const tabs = await chrome.tabs.query({ url: "https://gemini.google.com/*" });
  let targetTab = null;

  if (tabId) {
    targetTab = tabs.find((t) => t.id === Number(tabId));
  }
  if (!targetTab && targetUrl) {
    const cleanTarget = targetUrl.split("?")[0].replace(/\/$/, "");
    targetTab = tabs.find((t) => (t.url || "").split("?")[0].replace(/\/$/, "") === cleanTarget)
      || tabs.find((t) => (t.url || "").includes(cleanTarget))
      || tabs.find((t) => (t.title || "").toLowerCase().includes(targetUrl.toLowerCase()));
  }
  if (!targetTab && targetUrl && targetUrl.startsWith("https://gemini.google.com")) {
    targetTab = await chrome.tabs.create({ url: targetUrl, active: false });
    preventTabDiscard(targetTab.id);
    await waitForTabComplete(targetTab.id);
  }
  if (!targetTab) {
    if (tabs.length > 0) {
      targetTab = tabs.find((t) => !tabBusyMap.has(t.id)) || tabs[0];
    } else {
      targetTab = await chrome.tabs.create({ url: "https://gemini.google.com/app", active: false });
      preventTabDiscard(targetTab.id);
      await waitForTabComplete(targetTab.id);
    }
  }
  return targetTab;
}

async function handleSelfTest(id, attempt) {
  const tabs = await chrome.tabs.query({ url: "https://gemini.google.com/*" });
  const results = await Promise.all(
    tabs.map(async (t) => {
      preventTabDiscard(t.id);
      try {
        const res = await ensureContentScriptAndSend(t.id, { type: "SELF_TEST" });
        return {
          tabId: t.id,
          active: t.active,
          busy: tabBusyMap.has(t.id),
          ...(res || { ok: false, error: "empty_self_test_response" })
        };
      } catch (err) {
        return {
          tabId: t.id,
          active: t.active,
          busy: tabBusyMap.has(t.id),
          ok: false,
          error: (err && err.message) || String(err),
          url: t.url,
          title: t.title
        };
      }
    })
  );

  return {
    id,
    attempt,
    ok: true,
    selfTest: results
  };
}

async function handleTask(task) {
  const { id, action, targetUrl, tabId, prompt } = task;
  const attempt = task.attempt || 1;

  if (action === "LIST_TABS") {
    const tabs = await chrome.tabs.query({ url: "https://gemini.google.com/*" });
    for (const t of tabs) {
      preventTabDiscard(t.id);
    }
    return {
      id,
      attempt,
      ok: true,
      tabs: tabs.map((t) => ({
        id: t.id,
        url: t.url,
        title: t.title,
        active: t.active,
        busy: tabBusyMap.has(t.id)
      }))
    };
  }

  if (action === "SELF_TEST") {
    return await handleSelfTest(id, attempt);
  }

  if (action === "ASK") {
    const targetTab = await resolveAskTargetTab(targetUrl, tabId);
    preventTabDiscard(targetTab.id);

    const locked = await acquireTabLock(targetTab.id, 4000);
    if (!locked) {
      return {
        id,
        attempt,
        ok: false,
        error: "tab_busy",
        errorType: "tab_busy",
        tabId: targetTab.id
      };
    }

    const isRetry = Boolean(task.isRetry);
    const promptHash = task.promptHash || task.prompt_hash || null;
    const startTimeoutMs = Number(task.startTimeoutMs) || 25000;
    const idleTimeoutMs = Number(task.idleTimeoutMs) || 25000;
    const hardCapMs = Number(task.hardCapMs || task.timeoutMs) || 300000;

    try {
      let afterReload = false;

      if (isRetry) {
        const prevFailure = lastTabErrorMap.get(targetTab.id);
        const prevErrorType =
          task.prevErrorType ||
          task.lastErrorType ||
          (prevFailure && prevFailure.errorType) ||
          null;
        const isStallOrNoStart =
          prevErrorType === "stream_stalled" || prevErrorType === "no_response_started";

        let needReload = attempt >= 3;
        if (!needReload && isStallOrNoStart) {
          if (prevFailure && prevFailure.hasRetryButton === false) {
            needReload = true;
          } else {
            try {
              const checkRes = await ensureContentScriptAndSend(targetTab.id, { type: "CHECK_RETRY" });
              if (!checkRes || !checkRes.hasRetryButton) {
                needReload = true;
              }
            } catch (_) {
              needReload = true;
            }
          }
        }

        if (needReload) {
          await chrome.tabs.reload(targetTab.id);
          await waitForTabComplete(targetTab.id);
          afterReload = true;
        }
      }

      const res = await ensureContentScriptAndSend(targetTab.id, {
        type: "ASK_GEMINI",
        prompt,
        promptHash,
        isRetry,
        afterReload,
        attempt,
        startTimeoutMs,
        idleTimeoutMs,
        hardCapMs
      });

      if (!res || !res.ok) {
        const errorType = (res && res.errorType) || null;
        const hasRetryButton = Boolean(res && res.hasRetryButton);
        lastTabErrorMap.set(targetTab.id, {
          errorType,
          hasRetryButton,
          attempt,
          promptHash,
          ts: Date.now()
        });
        return {
          id,
          attempt,
          ok: false,
          error: (res && res.error) || "Không nhận được phản hồi từ tab Gemini.",
          errorType,
          hasRetryButton,
          selector_fallback_used: (res && res.selector_fallback_used) || null,
          tabId: targetTab.id,
          url: (res && res.url) || targetTab.url
        };
      }

      lastTabErrorMap.delete(targetTab.id);
      return {
        id,
        attempt,
        ok: true,
        answer: res.answer,
        selector_fallback_used: res.selector_fallback_used || null,
        tabId: targetTab.id,
        url: res.url || targetTab.url,
        title: res.title || targetTab.title,
        reusedExistingAnswer: Boolean(res.reusedExistingAnswer)
      };
    } catch (err) {
      const errorType = (err && err.errorType) || null;
      lastTabErrorMap.set(targetTab.id, {
        errorType,
        hasRetryButton: false,
        attempt,
        promptHash,
        ts: Date.now()
      });
      return {
        id,
        attempt,
        ok: false,
        error: (err && err.message) || String(err),
        errorType,
        tabId: targetTab.id
      };
    } finally {
      tabBusyMap.delete(targetTab.id);
    }
  }

  return { id, attempt, ok: false, error: `Action không hợp lệ: ${action}` };
}

async function postResult(payload) {
  if (!bridgeToken) return;
  try {
    await fetch(`${BRIDGE_URL}/ext/result`, {
      method: "POST",
      headers: buildAuthHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify(payload)
    });
  } catch (_) {}
}

async function sendResult(result) {
  if (ws && ws.readyState === WebSocket.OPEN) {
    try {
      ws.send(JSON.stringify({ type: "result", ...result }));
      return;
    } catch (_) {}
  }
  await postResult(result);
}

async function runTaskAndReply(task) {
  try {
    const result = await handleTask(task);
    await sendResult(result);
  } catch (err) {
    await sendResult({
      id: task.id,
      attempt: task.attempt || 1,
      ok: false,
      error: err && err.message ? err.message : String(err),
      errorType: (err && err.errorType) || null
    });
  }
}

function handleWsMessage(rawData) {
  let msg;
  try {
    msg = JSON.parse(rawData);
  } catch (_) {
    return;
  }
  if (!msg || typeof msg !== "object") return;
  if (msg.type === "pong") return;

  if (msg.type === "task" && msg.task) {
    // Xử lý bất đồng bộ để có thể chạy song song nhiều tab khác nhau
    void runTaskAndReply(msg.task);
  }
}

function stopPingTimer() {
  if (pingTimer) {
    clearInterval(pingTimer);
    pingTimer = null;
  }
}

function startPingTimer(socket) {
  stopPingTimer();
  pingTimer = setInterval(() => {
    if (ws !== socket || socket.readyState !== WebSocket.OPEN) {
      stopPingTimer();
      return;
    }
    try {
      socket.send(JSON.stringify({ type: "ping", ts: Date.now() }));
    } catch (_) {
      try {
        socket.close();
      } catch (__) {}
    }
  }, HEARTBEAT_INTERVAL_MS);
}

function scheduleReconnect() {
  if (!bridgeToken || reconnectTimer) return;
  const delay = BACKOFF_STEPS_MS[Math.min(backoffIndex, BACKOFF_STEPS_MS.length - 1)];
  backoffIndex = Math.min(backoffIndex + 1, BACKOFF_STEPS_MS.length - 1);
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    void ensureWebSocketConnected();
  }, delay);
}

function closeWebSocket() {
  stopPingTimer();
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  isConnecting = false;
  const old = ws;
  ws = null;
  if (old) {
    try {
      old.onopen = null;
      old.onmessage = null;
      old.onerror = null;
      old.onclose = null;
      old.close();
    } catch (_) {}
  }
}

async function ensureWebSocketConnected(forceReconnect = false) {
  if (!tokenLoaded) {
    await loadBridgeToken();
  }
  if (!bridgeToken) {
    closeWebSocket();
    return;
  }
  if (!forceReconnect) {
    if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
      return;
    }
    if (isConnecting) {
      return;
    }
  } else {
    closeWebSocket();
  }

  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }

  isConnecting = true;
  try {
    const wsUrl = `${WS_BRIDGE_URL}/ws/extension?token=${encodeURIComponent(bridgeToken)}`;
    const socket = new WebSocket(wsUrl);
    ws = socket;

    socket.onopen = () => {
      if (ws !== socket) {
        try { socket.close(); } catch (_) {}
        return;
      }
      isConnecting = false;
      backoffIndex = 0;
      startPingTimer(socket);
    };

    socket.onmessage = (event) => {
      if (ws !== socket) return;
      handleWsMessage(event.data);
    };

    socket.onerror = () => {
      if (ws !== socket) return;
      try {
        if (socket.readyState === WebSocket.CONNECTING || socket.readyState === WebSocket.OPEN) {
          socket.close();
        }
      } catch (_) {}
    };

    socket.onclose = () => {
      if (ws !== socket) return;
      ws = null;
      isConnecting = false;
      stopPingTimer();
      scheduleReconnect();
    };
  } catch (_) {
    ws = null;
    isConnecting = false;
    stopPingTimer();
    scheduleReconnect();
  }
}

function ensureKeepaliveAlarm() {
  chrome.alarms.create("keepalive", { periodInMinutes: 0.5 });
}

chrome.runtime.onInstalled.addListener(() => {
  ensureKeepaliveAlarm();
  void ensureWebSocketConnected();
});

chrome.runtime.onStartup.addListener(() => {
  ensureKeepaliveAlarm();
  void ensureWebSocketConnected();
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm && alarm.name === "keepalive") {
    void ensureWebSocketConnected();
  }
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg) return false;

  if (msg.type === "KEEPALIVE") {
    void ensureWebSocketConnected();
    return false;
  }

  if (msg.type === "SLEEP") {
    const ms = Math.max(0, Math.min(Number(msg.ms) || 0, 60000));
    setTimeout(() => {
      try {
        sendResponse({ ok: true });
      } catch (_) {}
    }, ms);
    return true;
  }

  return false;
});

ensureKeepaliveAlarm();
void ensureWebSocketConnected();
