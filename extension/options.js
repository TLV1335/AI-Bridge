const BRIDGE_URL = "http://127.0.0.1:8765";

const tokenInput = document.getElementById("tokenInput");
const toggleBtn = document.getElementById("toggleBtn");
const saveBtn = document.getElementById("saveBtn");
const testBtn = document.getElementById("testBtn");
const statusBox = document.getElementById("statusBox");

function showStatus(kind, message) {
  statusBox.className = `status show ${kind}`;
  statusBox.textContent = message;
}

async function loadSavedToken() {
  try {
    const { bridgeToken } = await chrome.storage.local.get(["bridgeToken"]);
    if (bridgeToken) {
      tokenInput.value = bridgeToken;
      showStatus("ok", "Đã nạp token đã lưu trong chrome.storage.local.");
    }
  } catch (err) {
    showStatus("err", `Không thể đọc storage: ${err.message || String(err)}`);
  }
}

toggleBtn.addEventListener("click", () => {
  const isHidden = tokenInput.type === "password";
  tokenInput.type = isHidden ? "text" : "password";
  toggleBtn.textContent = isHidden ? "Ẩn" : "Hiện";
});

saveBtn.addEventListener("click", async () => {
  const bridgeToken = tokenInput.value.trim();
  if (!bridgeToken) {
    showStatus("warn", "Vui lòng nhập Bridge Token trước khi lưu.");
    return;
  }
  saveBtn.disabled = true;
  try {
    await chrome.storage.local.set({ bridgeToken });
    showStatus("ok", "Đã lưu Bridge Token thành công.");
  } catch (err) {
    showStatus("err", `Lỗi khi lưu token: ${err.message || String(err)}`);
  } finally {
    saveBtn.disabled = false;
  }
});

testBtn.addEventListener("click", async () => {
  const bridgeToken = tokenInput.value.trim();
  if (!bridgeToken) {
    showStatus("warn", "Chưa có Bridge Token để kiểm tra.");
    return;
  }

  testBtn.disabled = true;
  showStatus("warn", "Đang kiểm tra kết nối tới 127.0.0.1:8765...");

  try {
    const resp = await fetch(`${BRIDGE_URL}/health`, {
      method: "GET",
      headers: {
        "X-Bridge-Token": bridgeToken
      },
      cache: "no-store"
    });

    if (resp.ok) {
      let health = {};
      try {
        health = await resp.json();
      } catch (_) {}

      const wsConnected = Boolean(health.ws_connected);
      const queuePaused = Boolean(health.queue_paused);
      const pauseReason = health.pause_reason || health.queue_pause_reason || "";
      const wsText = wsConnected
        ? "WebSocket: Đã kết nối (ws_connected: true)."
        : "WebSocket: Chưa kết nối (ws_connected: false).";

      if (queuePaused) {
        const reasonSuffix = pauseReason ? ` Lý do: ${pauseReason}.` : "";
        showStatus(
          "warn",
          `Bridge Server đang hoạt động và token hợp lệ. ${wsText} CẢNH BÁO: Hàng đợi đang bị tạm dừng (queue_paused = true)!${reasonSuffix}`
        );
      } else if (!wsConnected) {
        showStatus(
          "warn",
          `Bridge Server đang hoạt động và token hợp lệ, nhưng ${wsText}`
        );
      } else {
        showStatus(
          "ok",
          `Kết nối thành công! Bridge Server đang hoạt động, token hợp lệ. ${wsText}`
        );
      }
    } else if (resp.status === 401 || resp.status === 403) {
      showStatus("err", `Sai token (HTTP ${resp.status}). Vui lòng kiểm tra lại tệp .bridge_token.`);
    } else {
      showStatus("warn", `Server phản hồi bất thường (HTTP ${resp.status}).`);
    }
  } catch (_) {
    showStatus("err", "Server chưa bật hoặc không thể kết nối tới http://127.0.0.1:8765.");
  } finally {
    testBtn.disabled = false;
  }
});

loadSavedToken();
